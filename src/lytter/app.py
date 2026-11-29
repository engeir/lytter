"""Simple FastAPI application for personal music statistics."""

import datetime
import json
import math
import os
import re
import sqlite3
import threading
import time as _time
import unicodedata
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote, unquote

import requests
import uvicorn
from dotenv import load_dotenv
from rapidfuzz import fuzz, process

try:
    import lyricsgenius as _lyricsgenius
except ImportError:
    _lyricsgenius = None  # type: ignore[no-redef]

try:
    import pandas as pd
    import plotly.express as px
    import plotly.graph_objects as go
    from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
    from fastapi.concurrency import run_in_threadpool
    from fastapi.middleware.gzip import GZipMiddleware
    from fastapi.responses import HTMLResponse
    from fastapi.staticfiles import StaticFiles
    from fastapi.templating import Jinja2Templates

    from lytter import charts
except ImportError as e:
    print(f"Import error: {e}")
    print("Please install dependencies with: uv sync")

load_dotenv()

# Get package directory for templates and static files
_PKG_DIR = Path(__file__).parent
DB_NAME = Path("music.db")

app = FastAPI(title="Music Stats", description="Personal music statistics dashboard")

# Setup templates and static files
templates = Jinja2Templates(directory=str(_PKG_DIR / "templates"))

# Add custom Jinja2 filter for URL encoding
templates.env.filters["urlencode"] = lambda s: quote(str(s), safe="")

app.add_middleware(GZipMiddleware, minimum_size=500)

app.mount("/static", StaticFiles(directory=str(_PKG_DIR / "static")), name="static")

# Constants
CONSECUTIVE_SCROBBLES_THRESHOLD = 50
# Minimum valid scrobble timestamp: 2000-01-01 00:00:00 UTC
# Last.fm launched in 2002; anything before 2000 is a corrupt epoch artifact.
MINIMUM_VALID_TIMESTAMP = 946684800
# Time window in seconds for near-duplicate scrobble detection
# Scrobbles of the same artist+album+track within this window are considered duplicates
DUPLICATE_WINDOW_SECONDS = 60
MUSICBRAINZ_USER_AGENT = "lytter/1.0 (https://github.com/engeir/lytter)"
# MusicBrainz rate limit: 1 req/sec
MUSICBRAINZ_RATE_LIMIT_SECONDS = 1.1
MUSICBRAINZ_RETRIES = 2
MUSICBRAINZ_BACKOFF_SECONDS = 1.1
MUSICBRAINZ_SERVER_ERROR = 500
# One pace for all search calls: concurrent pages must not 503 each other
_MB_SEARCH_LOCK = threading.Lock()
MUSICBRAINZ_SEARCH_URL = "https://musicbrainz.org/ws/2/recording/"
DEEZER_SEARCH_URL = "https://api.deezer.com/search"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_SEARCH_URL = "https://api.spotify.com/v1/search"
LISTENBRAINZ_API_URL = "https://api.listenbrainz.org/1/user/{}/listens"
LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"
# shortcut: the algorithm name is a generated model name, recheck when ListenBrainz re-trains their similarity models
LB_SIMILAR_ARTISTS_ALGORITHM = "session_based_days_1800_session_300_contribution_3_threshold_10_limit_100_filter_True_skip_30"
DURATION_RETRY_DAYS = 30
LYRICS_RETRY_DAYS = 90
GENRES_RETRY_DAYS = 90
METADATA_RETRY_DAYS = 30
NOW_PLAYING_CACHE_SECONDS = 25

# Background fetches sleep and wait on locks; keep them off the request threadpool
_fetch_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="lytter-fetch")


def _bg(fn, *args) -> None:
    """Run a fetch task in the dedicated pool and log any crash."""
    future = _fetch_pool.submit(fn, *args)
    future.add_done_callback(_log_task_error)


def _log_task_error(future) -> None:
    """Print the exception of a failed background fetch, if any."""
    error = future.exception()
    if error is not None:
        print(f"Background fetch error: {error}")

_spotify_token: dict[str, object] = {}  # keys: access_token, expires_at
_now_playing_cache: dict[str, object] = {}  # keys: track, expires_at

_VARIANT_RE = re.compile(
    r"\s*[-–(]\s*"
    r"(remaster(ed)?|demo|radio\s+edit|acoustic|extended|"
    r"instrumental|remix|single|edit|version|bonus\s+track)\b.*$",
    re.IGNORECASE,
)
_DATE_DOT_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{2,4})\b")
_FEAT_PAREN_RE = re.compile(
    r"[\(\[]\s*(?:feat\.?|ft\.?|featuring)\s+([^\)\]]+)[\)\]]",
    re.IGNORECASE,
)
_FEAT_BARE_RE = re.compile(r"\b(?:feat|ft|featuring)\.?(?=\s|$)", re.IGNORECASE)
_LISTENING_UNIT_RE = re.compile(r"\s*[\(\[]\s*on\s+[^)\]]+[\)\]]\s*$", re.IGNORECASE)


def normalize_text(text: str) -> str:
    """Normalize Unicode text by removing accents and diacritics.

    This allows searching for "u" to match "ü", "Lut" to match "Lüt", etc.
    Uses NFD (Canonical Decomposition) + filtering of combining characters.

    Parameters
    ----------
    text : str
        Text to normalize

    Returns
    -------
    str
        Normalized text with accents removed

    Examples
    --------
    >>> normalize_text("Lüt")
    'Lut'
    >>> normalize_text("café")
    'cafe'
    """
    # NFD = Canonical Decomposition (e.g., "ü" -> "u" + combining diaeresis)
    nfd = unicodedata.normalize("NFD", text)
    # Remove combining characters (accents, diacritics, etc.)
    return "".join(char for char in nfd if unicodedata.category(char) != "Mn")


def normalize_name(s: str, field: str = "artist") -> str:
    """Produce a normalized grouping key for an artist, album, or track name.

    Parameters
    ----------
    s : str
        Raw name string.
    field : str
        One of "artist", "album", "track". Track gets feat. normalization.

    Returns
    -------
    str
        Lowercase, diacritic-free, whitespace-collapsed key.
    """
    if not s:
        return ""
    # 1. NFC unicode normalization
    s = unicodedata.normalize("NFC", s)
    # 2. Whitespace
    s = " ".join(s.split())
    # 3. Lowercase
    s = s.lower()
    # 4. Strip diacritics
    nfd = unicodedata.normalize("NFD", s)
    s = "".join(c for c in nfd if unicodedata.category(c) != "Mn")
    # 5. Feat. normalization — track only
    if field == "track":
        s = _FEAT_PAREN_RE.sub(r"feat. \1", s)
        s = _FEAT_BARE_RE.sub("feat.", s)
        s = " ".join(s.split())
    # 6. Ampersand (with surrounding spaces only)
    s = s.replace(" & ", " and ")
    return s


def clean_artist_name(s: str) -> str:
    """Strip trailing `(on <listening unit>)` scrobbler artefact.

    Only a final bracketed group starting with 'on' plus a unit name is
    removed, and never when it would leave the artist name empty.
    """
    match = _LISTENING_UNIT_RE.search(s)
    if not match:
        return s
    cleaned = " ".join(s[: match.start()].split())
    return cleaned or s


def backfill_keys(conn: sqlite3.Connection) -> None:
    """Populate artist_key/album_key/track_key for rows where they are NULL."""
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, artist, album, track FROM musiclibrary WHERE artist_key IS NULL"
    )
    rows = cursor.fetchall()
    for row_id, artist, album, track in rows:
        cursor.execute(
            "UPDATE musiclibrary SET artist_key=?, album_key=?, track_key=? WHERE id=?",
            (
                normalize_name(artist, "artist"),
                normalize_name(album or "", "album"),
                normalize_name(track, "track"),
                row_id,
            ),
        )
    conn.commit()


def init_db():
    """Initialize database with table if it doesn't exist."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS musiclibrary (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                artist TEXT NOT NULL,
                artist_mbid TEXT,
                album TEXT,
                album_mbid TEXT,
                track TEXT NOT NULL,
                track_mbid TEXT,
                timestamp INTEGER UNIQUE NOT NULL,
                artist_key TEXT,
                album_key TEXT,
                track_key TEXT
            )
        """)
        # Migrate existing DBs that predate key columns
        cursor.execute("PRAGMA table_info(musiclibrary)")
        existing_cols = {row[1] for row in cursor.fetchall()}
        for col in ("artist_key", "album_key", "track_key"):
            if col not in existing_cols:
                cursor.execute(f"ALTER TABLE musiclibrary ADD COLUMN {col} TEXT")  # noqa: S608
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_artist_key
            ON musiclibrary(artist_key)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_artist_album_key
            ON musiclibrary(artist_key, album_key)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_artist_track_key
            ON musiclibrary(artist_key, track_key)
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS track_durations (
                artist TEXT NOT NULL,
                track TEXT NOT NULL,
                duration_ms INTEGER,
                fetched_at INTEGER NOT NULL,
                PRIMARY KEY (artist, track)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS lyrics (
                artist TEXT NOT NULL,
                track TEXT NOT NULL,
                lyrics TEXT,
                fetched_at INTEGER NOT NULL,
                PRIMARY KEY (artist, track)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS artist_genres (
                artist TEXT PRIMARY KEY,
                tags TEXT NOT NULL,
                fetched_at INTEGER NOT NULL
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS track_audio_features (
                artist TEXT NOT NULL,
                track TEXT NOT NULL,
                spotify_id TEXT,
                danceability REAL,
                energy REAL,
                valence REAL,
                tempo REAL,
                acousticness REAL,
                instrumentalness REAL,
                fetched_at INTEGER NOT NULL,
                PRIMARY KEY (artist, track)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS track_metadata (
                artist TEXT NOT NULL,
                track TEXT NOT NULL,
                release_date TEXT,
                popularity INTEGER,
                album_art_url TEXT,
                global_listeners INTEGER,
                global_plays INTEGER,
                fetched_at INTEGER NOT NULL,
                PRIMARY KEY (artist, track)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS artist_metadata (
                artist TEXT PRIMARY KEY,
                bio TEXT,
                similar_artists TEXT,
                fetched_at INTEGER NOT NULL
            )
        """)
        backfill_keys(conn)


init_db()


def format_track_duration(ms: int) -> str:
    """Format milliseconds as M:SS track duration (e.g. 302000 → '5:02')."""
    total_sec = ms // 1000
    return f"{total_sec // 60}:{total_sec % 60:02d}"


def format_listening_time(total_ms: float) -> str:
    """Format milliseconds into human-readable time string."""
    total_min = total_ms / 60_000
    if total_min < 60:  # noqa: PLR2004
        return f"{int(total_min)} min"
    hours = int(total_min // 60)
    mins = int(total_min % 60)
    if hours >= 48:  # noqa: PLR2004
        return f"{hours}h"
    return f"{hours}h {mins}m"


def compute_listening_time(
    conn: sqlite3.Connection,
    tracks_plays: list[tuple[str, str, int]],
) -> tuple[str | None, int, int]:
    """Compute total listening time for (artist, track, play_count) tuples.

    Returns (formatted_time_or_None, known_count, total_unique_count).
    Returns None as time if no cached durations exist yet.
    """
    cursor = conn.cursor()
    total_ms = 0.0
    known = 0
    for artist, track, plays in tracks_plays:
        cursor.execute(
            "SELECT duration_ms FROM track_durations WHERE artist = ? AND track = ?",
            (artist, track),
        )
        row = cursor.fetchone()
        if row and row[0]:
            total_ms += row[0] * plays
            known += 1
    if known == 0:
        return None, 0, len(tracks_plays)
    return format_listening_time(total_ms), known, len(tracks_plays)


def _clean_track_title(title: str) -> str | None:
    """Strip non-live variant suffixes from a track title.

    Removes "- Remastered", "- Demo", "- Radio Edit" etc. so a MusicBrainz
    name search can match the canonical recording. Live tracks are intentionally
    left unchanged — stripping "- Live at..." would return the wrong duration.
    """
    cleaned = _VARIANT_RE.sub("", title).strip()
    return cleaned if cleaned != title else None


def _normalize_title(title: str) -> str:
    """Normalize date separators for consistent API searches.

    Converts dot-separated dates (24.03.23) to slash-separated (24/03/23)
    so Deezer and MusicBrainz can match titles regardless of date format.
    """
    return _DATE_DOT_RE.sub(r"\1/\2/\3", title)


def _fuzzy_cache_lookup(
    conn: sqlite3.Connection, artist: str, track: str
) -> int | None:
    """Check track_durations for a cached entry with a very similar title.

    Returns the cached duration_ms if a title with ≥95% similarity is found,
    allowing date-format variants and minor punctuation differences to reuse
    an already-fetched duration without hitting any external API.
    """
    cursor = conn.cursor()
    cursor.execute(
        "SELECT track, duration_ms FROM track_durations WHERE artist = ? AND duration_ms IS NOT NULL",
        (artist,),
    )
    for cached_track, cached_ms in cursor.fetchall():
        if fuzz.ratio(track, cached_track) >= 95:  # noqa: PLR2004
            return cached_ms
    return None


def find_similar_tracks(
    conn: sqlite3.Connection,
    artist: str,
    track: str,
    current_duration_ms: int | None,
) -> list[dict]:
    """Find other tracks by the same artist that look like the same recording.

    Criteria (either condition):
    - Title similarity ≥ 95%, OR
    - Title similarity ≥ 50% AND durations within 5 seconds of each other

    Returns list of dicts with keys: track, plays, duration_ms, similarity.
    Excludes the current track itself. Sorted by play count descending.
    """
    cursor = conn.cursor()
    artist_key = normalize_name(artist, "artist")
    track_key_input = normalize_name(track, "track")
    cursor.execute(
        """
        SELECT
            (SELECT m2.track FROM musiclibrary m2
             WHERE m2.artist_key = m.artist_key AND m2.track_key = m.track_key
             GROUP BY m2.track ORDER BY COUNT(*) DESC LIMIT 1) AS track,
            COUNT(*) as plays,
            MAX(td.duration_ms) as duration_ms
        FROM musiclibrary m
        LEFT JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
        WHERE m.artist_key = ?
        GROUP BY m.track_key
        """,
        (artist_key,),
    )
    similar = []
    for other_track, plays, other_ms in cursor.fetchall():
        if normalize_name(other_track, "track") == track_key_input:
            continue
        score = fuzz.ratio(
            normalize_name(track, "track"), normalize_name(other_track, "track")
        )
        duration_match = (
            current_duration_ms is not None
            and other_ms is not None
            and abs(current_duration_ms - other_ms) <= 5_000  # noqa: PLR2004
        )
        if score >= 95 or (score >= 50 and duration_match):  # noqa: PLR2004
            similar.append(
                {
                    "track": other_track,
                    "plays": plays,
                    "duration_ms": other_ms,
                    "similarity": round(score),
                }
            )
    return sorted(similar, key=lambda x: x["plays"], reverse=True)


def _mb_name_search(artist: str, track: str) -> int | None:
    """Search MusicBrainz by artist + track name.

    Returns ms or None.
    """
    resp = requests.get(
        MUSICBRAINZ_SEARCH_URL,
        params={
            "query": f'recording:"{track}" AND artist:"{artist}"',
            "fmt": "json",
            "limit": "1",
        },
        headers={"User-Agent": MUSICBRAINZ_USER_AGENT},
        timeout=10,
    )
    if resp.status_code == 200:  # noqa: PLR2004
        recordings = resp.json().get("recordings", [])
        if recordings and recordings[0].get("length"):
            return int(recordings[0]["length"])
    return None


def _deezer_search(artist: str, track: str) -> int | None:
    """Search Deezer by artist + track name.

    Returns ms or None.

    Deezer's search handles title format variations (e.g. "Title - Live at X"
    matches "Title (Live at X)") and covers independent streaming releases well.
    No authentication required.
    """
    resp = requests.get(
        DEEZER_SEARCH_URL,
        params={"q": f'track:"{track}" artist:"{artist}"', "limit": "1"},
        headers={"User-Agent": MUSICBRAINZ_USER_AGENT},
        timeout=10,
    )
    if resp.status_code == 200:  # noqa: PLR2004
        items = resp.json().get("data", [])
        if items and items[0].get("duration"):
            return items[0]["duration"] * 1000  # Deezer returns seconds
    return None


def _spotify_get_token() -> str | None:
    """Return a valid Spotify bearer token, refreshing if needed.

    Returns None if SPOTIFY_CLIENT_ID/SPOTIFY_CLIENT_SECRET are not set or
    if the token request fails.
    """
    client_id = os.environ.get("SPOTIFY_CLIENT_ID")
    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET")
    if not client_id or not client_secret:
        return None
    now = _time.time()
    if not _spotify_token or float(str(_spotify_token.get("expires_at", 0))) <= now:
        resp = requests.post(
            SPOTIFY_TOKEN_URL,
            data={"grant_type": "client_credentials"},
            auth=(client_id, client_secret),
            timeout=10,
        )
        if resp.status_code != 200:  # noqa: PLR2004
            return None
        data = resp.json()
        _spotify_token["access_token"] = data["access_token"]
        _spotify_token["expires_at"] = now + int(data.get("expires_in", 3600)) - 60
    return str(_spotify_token["access_token"])


def _spotify_search(artist: str, track: str) -> int | None:
    """Search Spotify by artist + track name.

    Returns duration in ms or None. Requires SPOTIFY_CLIENT_ID and
    SPOTIFY_CLIENT_SECRET environment variables; returns None if absent.
    Token is cached in-process until expiry.
    """
    token = _spotify_get_token()
    if not token:
        return None
    resp = requests.get(
        SPOTIFY_SEARCH_URL,
        params={
            "q": f'track:"{track}" artist:"{artist}"',
            "type": "track",
            "limit": "1",
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )
    if resp.status_code == 200:  # noqa: PLR2004
        items = resp.json().get("tracks", {}).get("items", [])
        if items and items[0].get("duration_ms"):
            return int(items[0]["duration_ms"])
    return None


def _fetch_duration_from_mb(artist: str, track: str, mbid: str | None) -> int | None:
    """Fetch track duration using multiple sources in order of preference.

    1. MusicBrainz MBID lookup (exact, fast)
    2. Spotify search (high confidence, broad streaming coverage)
    3. Deezer search (handles variant title formats, covers independent releases)
    4. MusicBrainz name search, full title
    5. MusicBrainz name search, cleaned title (strips "- Remastered" etc.)

    Returns duration in milliseconds, or None if not found anywhere.
    """
    headers = {"User-Agent": MUSICBRAINZ_USER_AGENT}
    # 1. MusicBrainz MBID lookup
    if mbid:
        resp = requests.get(
            f"https://musicbrainz.org/ws/2/recording/{mbid}?fmt=json",
            headers=headers,
            timeout=10,
        )
        if resp.status_code == 200:  # noqa: PLR2004
            length = resp.json().get("length")
            if length:
                return int(length)
        _time.sleep(MUSICBRAINZ_RATE_LIMIT_SECONDS)
    search_title = _normalize_title(track)
    # 2. Spotify
    result = _spotify_search(artist, search_title)
    if result:
        return result
    # 3. Deezer
    result = _deezer_search(artist, search_title)
    if result:
        return result
    _time.sleep(MUSICBRAINZ_RATE_LIMIT_SECONDS)
    # 4. MusicBrainz name search, full title (date-normalized)
    result = _mb_name_search(artist, search_title)
    if result:
        return result
    _time.sleep(MUSICBRAINZ_RATE_LIMIT_SECONDS)
    # 5. MusicBrainz name search, cleaned title (non-live suffixes stripped)
    cleaned = _clean_track_title(search_title)
    if cleaned:
        result = _mb_name_search(artist, cleaned)
        if result:
            return result
    return None


def fetch_and_cache_durations(tracks: list[tuple[str, str, str | None]]) -> None:
    """Fetch real duration for (artist, track, mbid_or_None) pairs and cache them.

    Tries MusicBrainz MBID lookup, then MusicBrainz name search, then Spotify.
    Uses INSERT OR REPLACE so retries can overwrite stale NULL entries.
    """
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        for artist, track, mbid in tracks:
            duration_ms: int | None = None
            try:
                # Check cache first for a near-identical title (e.g. date format variants)
                duration_ms = _fuzzy_cache_lookup(conn, artist, track)
                if duration_ms is None:
                    duration_ms = _fetch_duration_from_mb(artist, track, mbid)
            except Exception:
                pass
            cursor.execute(
                "INSERT OR REPLACE INTO track_durations (artist, track, duration_ms, fetched_at) VALUES (?, ?, ?, ?)",
                (artist, track, duration_ms, int(_time.time())),
            )
            conn.commit()
            _time.sleep(MUSICBRAINZ_RATE_LIMIT_SECONDS)


def fetch_and_cache_lyrics(artist: str, track: str) -> None:
    """Fetch lyrics for a track and cache the result.

    Tries LRCLIB first, which needs no token. Falls back to Genius when a
    GENIUS_TOKEN exists. Stores NULL if no source finds lyrics, so the
    lookup waits LYRICS_RETRY_DAYS before another try.
    """
    lyrics: str | None = None
    try:
        resp = requests.get(
            LRCLIB_SEARCH_URL,
            params={"artist_name": artist, "track_name": track},
            headers={"User-Agent": MUSICBRAINZ_USER_AGENT},
            timeout=10,
        )
        if resp.status_code == 200:  # noqa: PLR2004
            for item in resp.json() or []:
                plain = (item.get("plainLyrics") or "").strip()
                if plain:
                    lyrics = plain
                    break
    except Exception:
        pass

    if lyrics is None and os.environ.get("GENIUS_TOKEN") and _lyricsgenius:
        try:
            genius = _lyricsgenius.Genius(
                os.environ["GENIUS_TOKEN"],
                remove_section_headers=False,
                skip_non_songs=True,
            )
            song = genius.search_song(track, artist)
            if song and song.lyrics:
                # lyricsgenius appends "X Embed" at the end — strip it
                raw = re.sub(r"\d*\s*Embed$", "", song.lyrics.strip()).strip()
                lyrics = raw or None
        except Exception:
            pass
    with sqlite3.connect(DB_NAME) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO lyrics (artist, track, lyrics, fetched_at) VALUES (?, ?, ?, ?)",
            (artist, track, lyrics, int(_time.time())),
        )


def find_artist_mbid(artist: str) -> str | None:
    """Find the MusicBrainz artist MBID for an artist name.

    Respects the MusicBrainz rate limit: sleeps once after the search call.
    """
    url = (
        "https://musicbrainz.org/ws/2/artist"
        f"?query=artist:%22{quote(artist)}%22&fmt=json&limit=1"
    )
    for attempt in range(MUSICBRAINZ_RETRIES + 1):
        with _MB_SEARCH_LOCK:
            try:
                resp = requests.get(
                    url, headers={"User-Agent": MUSICBRAINZ_USER_AGENT}, timeout=30
                )
                resp.raise_for_status()
                artists = resp.json().get("artists") or []
            except requests.HTTPError as e:
                status = e.response.status_code if e.response is not None else 0
                # Retry 5xx once per attempt; 4xx errors are permanent
                if status >= MUSICBRAINZ_SERVER_ERROR and attempt < MUSICBRAINZ_RETRIES:
                    _time.sleep(MUSICBRAINZ_BACKOFF_SECONDS * 2**attempt)
                    continue
                print(f"Error searching MusicBrainz for {artist}: {e}")
                break
            except Exception as e:
                print(f"Error searching MusicBrainz for {artist}: {e}")
                break
            else:
                if artists:
                    return str(artists[0]["id"])
            finally:
                _time.sleep(MUSICBRAINZ_RATE_LIMIT_SECONDS)
    return None


def fetch_and_cache_artist_genres(artist: str) -> None:
    """Fetch MusicBrainz tags for an artist and cache in the database.

    Stores an empty list if the lookup fails, to avoid hammering the API.
    Retried after GENRES_RETRY_DAYS if empty.
    """
    tags: list[dict[str, object]] = []
    try:
        headers = {"User-Agent": MUSICBRAINZ_USER_AGENT}
        mbid = find_artist_mbid(artist)
        if mbid:
            detail_url = f"https://musicbrainz.org/ws/2/artist/{mbid}?inc=tags&fmt=json"
            with _MB_SEARCH_LOCK:
                detail = requests.get(detail_url, headers=headers, timeout=30)
                detail.raise_for_status()
                _time.sleep(MUSICBRAINZ_RATE_LIMIT_SECONDS)
            mb_tags = detail.json().get("tags") or []
            tags = [
                {"tag": t["name"], "weight": int(t.get("count") or 0)}
                for t in sorted(
                    mb_tags, key=lambda t: t.get("count") or 0, reverse=True
                )[:10]
            ]
    except Exception as e:
        print(f"Error fetching MusicBrainz tags for {artist}: {e}")
    with sqlite3.connect(DB_NAME) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO artist_genres (artist, tags, fetched_at) VALUES (?, ?, ?)",
            (artist, json.dumps(tags), int(_time.time())),
        )


def _compute_streaks(conn: sqlite3.Connection) -> tuple[int, int]:
    """Compute current and longest scrobble streaks in days.

    Parameters
    ----------
    conn : sqlite3.Connection
        Open database connection.

    Returns
    -------
    tuple[int, int]
        (current_streak, longest_streak)
    """
    rows = conn.execute(
        "SELECT DISTINCT DATE(timestamp, 'unixepoch') FROM musiclibrary ORDER BY 1"
    ).fetchall()
    if not rows:
        return 0, 0
    dates = [datetime.date.fromisoformat(r[0]) for r in rows]
    today = datetime.date.today()
    longest = current = 1
    run = 1
    for i in range(1, len(dates)):
        if (dates[i] - dates[i - 1]).days == 1:
            run += 1
            longest = max(longest, run)
        else:
            run = 1
    # Current streak: count backwards from today
    current = 0
    for d in reversed(dates):
        expected = today - datetime.timedelta(days=current)
        if d == expected:
            current += 1
        elif d == expected - datetime.timedelta(days=1) and current == 0:
            # Last scrobble was yesterday — streak still alive
            current = 1
        else:
            break
    return current, longest


def _get_dashboard_stats(conn: sqlite3.Connection) -> dict[str, object]:
    """Query all dashboard summary statistics from an open DB connection.

    Parameters
    ----------
    conn : sqlite3.Connection
        Open database connection.

    Returns
    -------
    dict[str, object]
        Keys: total_scrobbles, unique_artists, unique_tracks, unique_albums,
        total_listening_time, listening_time_known_tracks,
        listening_time_total_tracks, current_streak, longest_streak.
    """
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM musiclibrary")
    total_scrobbles = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(DISTINCT artist_key) FROM musiclibrary")
    unique_artists = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(DISTINCT track_key) FROM musiclibrary")
    unique_tracks = cursor.fetchone()[0]
    cursor.execute(
        "SELECT COUNT(DISTINCT album_key) FROM musiclibrary WHERE album_key != ''"
    )
    unique_albums = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) as plays, MAX(td.duration_ms) as duration_ms
        FROM musiclibrary m
        LEFT JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
        GROUP BY m.artist_key, m.track_key
    """)
    rows = cursor.fetchall()
    total_ms = sum(row[0] * row[1] for row in rows if row[1])
    known_track_count = sum(1 for row in rows if row[1])
    total_track_count = len(rows)
    total_listening_time = (
        format_listening_time(total_ms) if known_track_count > 0 else None
    )
    current_streak, longest_streak = _compute_streaks(conn)

    return {
        "total_scrobbles": total_scrobbles,
        "unique_artists": unique_artists,
        "unique_tracks": unique_tracks,
        "unique_albums": unique_albums,
        "total_listening_time": total_listening_time,
        "listening_time_known_tracks": known_track_count,
        "listening_time_total_tracks": total_track_count,
        "current_streak": current_streak,
        "longest_streak": longest_streak,
    }


def _relative_time(ts: int) -> str:
    """Return a human-readable relative time string for a Unix timestamp.

    Parameters
    ----------
    ts : int
        Unix timestamp (seconds).

    Returns
    -------
    str
        E.g. "just now", "5m ago", "3h ago", "2d ago".
    """
    delta = int(_time.time()) - ts
    if delta < 60:  # noqa: PLR2004
        return "just now"
    if delta < 3600:  # noqa: PLR2004
        return f"{delta // 60}m ago"
    if delta < 86400:  # noqa: PLR2004
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def fetch_and_cache_track_metadata(
    artist: str, track: str, mbid: str | None = None
) -> None:
    """Fetch and cache release date, album art, popularity, and global stats.

    Sources tried in order:
    1. Spotify search (art, release_date, popularity) — if configured
    2. MusicBrainz MBID lookup (release_date) — if mbid provided and Spotify missed it
    3. ListenBrainz (global_listeners, global_plays, artist level)

    Always writes a row so the page stops retrying on failure.
    """
    release_date: str | None = None
    popularity: int | None = None
    album_art_url: str | None = None
    global_listeners: int | None = None
    global_plays: int | None = None

    token = _spotify_get_token()
    if token:
        try:
            resp = requests.get(
                SPOTIFY_SEARCH_URL,
                params={
                    "q": f'track:"{track}" artist:"{artist}"',
                    "type": "track",
                    "limit": "1",
                },
                headers={"Authorization": f"Bearer {token}"},
                timeout=10,
            )
            if resp.status_code == 200:  # noqa: PLR2004
                items = resp.json().get("tracks", {}).get("items", [])
                if items:
                    item = items[0]
                    popularity = item.get("popularity")
                    album = item.get("album", {})
                    release_date = album.get("release_date")
                    images = album.get("images", [])
                    if images:
                        album_art_url = images[0]["url"]
        except Exception:
            pass

    if not release_date and mbid:
        try:
            resp = requests.get(
                f"https://musicbrainz.org/ws/2/recording/{mbid}?fmt=json",
                headers={"User-Agent": MUSICBRAINZ_USER_AGENT},
                timeout=10,
            )
            if resp.status_code == 200:  # noqa: PLR2004
                release_date = resp.json().get("first-release-date")
            _time.sleep(MUSICBRAINZ_RATE_LIMIT_SECONDS)
        except Exception:
            pass

    try:
        artist_mbid = find_artist_mbid(artist)
        if artist_mbid:
            resp = requests.get(
                f"https://api.listenbrainz.org/1/stats/artist/{artist_mbid}/listeners",
                params={"range": "all_time"},
                headers={"User-Agent": MUSICBRAINZ_USER_AGENT},
                timeout=30,
            )
            resp.raise_for_status()
            payload = resp.json().get("payload") or {}
            listeners = payload.get("total_user_count")
            plays = payload.get("total_listen_count")
            global_listeners = int(listeners) if listeners else None
            global_plays = int(plays) if plays else None
    except Exception as e:
        print(f"Error fetching ListenBrainz stats for {artist}: {e}")

    with sqlite3.connect(DB_NAME) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO track_metadata
               (artist, track, release_date, popularity, album_art_url,
                global_listeners, global_plays, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                artist,
                track,
                release_date,
                popularity,
                album_art_url,
                global_listeners,
                global_plays,
                int(_time.time()),
            ),
        )


def fetch_and_cache_artist_metadata(artist: str) -> None:
    """Fetch and cache artist bio from Wikipedia and similar artists from ListenBrainz.

    Always writes a row (NULLs on failure) so the page stops retrying.
    """
    bio: str | None = None
    similar: list[dict[str, object]] = []
    try:
        artist_mbid = find_artist_mbid(artist)
    except Exception as e:
        print(f"Error finding MusicBrainz artist {artist}: {e}")
        artist_mbid = None
    if artist_mbid:
        try:
            url = (
                "https://labs.api.listenbrainz.org/similar-artists/json"
                f"?artist_mbids={artist_mbid}&algorithm={LB_SIMILAR_ARTISTS_ALGORITHM}"
            )
            resp = requests.get(
                url, headers={"User-Agent": MUSICBRAINZ_USER_AGENT}, timeout=30
            )
            resp.raise_for_status()
            # Labs scores are unbounded counts; normalise against the top score
            items = [
                item
                for item in (resp.json() or [])
                if item.get("name") and item.get("score") is not None
            ]
            top = max(1, max((item["score"] for item in items), default=1))
            similar = [
                {"artist": item["name"], "match": round(item["score"] / top, 2)}
                for item in items[:5]
            ]
        except Exception as e:
            print(f"Error fetching similar artists for {artist}: {e}")
        try:
            rels_url = (
                f"https://musicbrainz.org/ws/2/artist/{artist_mbid}"
                "?inc=url-rels&fmt=json"
            )
            with _MB_SEARCH_LOCK:
                rels_resp = requests.get(
                    rels_url, headers={"User-Agent": MUSICBRAINZ_USER_AGENT}, timeout=30
                )
                rels_resp.raise_for_status()
                _time.sleep(MUSICBRAINZ_RATE_LIMIT_SECONDS)
            relations = rels_resp.json().get("relations") or []
            wiki_url = next(
                (
                    r["url"]["resource"]
                    for r in relations
                    if r.get("type") == "wikipedia"
                    and "en.wikipedia.org" in (r.get("url", {}).get("resource") or "")
                ),
                None,
            )
            if not wiki_url:
                # Many MB artists link Wikipedia through a wikidata relation
                wikidata_url = next(
                    (
                        r["url"]["resource"]
                        for r in relations
                        if r.get("type") == "wikidata"
                    ),
                    None,
                )
                if wikidata_url:
                    qid = wikidata_url.rsplit("/wiki/", 1)[-1]
                    entity = requests.get(
                        f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json",
                        headers={"User-Agent": MUSICBRAINZ_USER_AGENT},
                        timeout=30,
                    )
                    entity.raise_for_status()
                    entities = entity.json().get("entities", {}).get(qid, {})
                    title = entities.get("sitelinks", {}).get("enwiki", {}).get("title")
                    if title:
                        wiki_url = (
                            f"https://en.wikipedia.org/wiki/{quote(title, safe='')}"
                        )
            if wiki_url:
                # Relations arrive percent-encoded; unquote once, then quote safely
                title = unquote(wiki_url.rsplit("/wiki/", 1)[-1])
                summary = requests.get(
                    "https://en.wikipedia.org/api/rest_v1/page/summary/"
                    f"{quote(title, safe='')}",
                    headers={"User-Agent": MUSICBRAINZ_USER_AGENT},
                    timeout=30,
                )
                summary.raise_for_status()
                bio = summary.json().get("extract") or None
        except Exception as e:
            print(f"Error fetching Wikipedia bio for {artist}: {e}")
    with sqlite3.connect(DB_NAME) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO artist_metadata (artist, bio, similar_artists, fetched_at) VALUES (?, ?, ?, ?)",
            (artist, bio, json.dumps(similar), int(_time.time())),
        )


def parse_lb_listens(payload: dict) -> list[dict]:
    """Flatten a ListenBrainz listens payload into plain scrobble dicts.

    Keys: artist, album, track, timestamp, artist_mbid, album_mbid, track_mbid.
    Missing release data comes through as an empty album and a NULL album MBID.
    """
    listens = []
    for listen in payload.get("payload", {}).get("listens", []):
        meta = listen.get("track_metadata") or {}
        info = meta.get("additional_info") or {}
        mapping = info.get("mbid_mapping") or {}
        artist_mbids = info.get("artist_mbids") or mapping.get("artist_mbids") or []
        release_mbid = info.get("release_mbid") or mapping.get("release_mbid")
        listens.append(
            {
                "artist": meta.get("artist_name") or "",
                "album": meta.get("release_name") or "",
                "track": meta.get("track_name") or "",
                "timestamp": int(listen.get("listened_at") or 0),
                "artist_mbid": artist_mbids[0] if artist_mbids else None,
                "album_mbid": release_mbid,
                "track_mbid": info.get("recording_mbid")
                or mapping.get("recording_mbid"),
            }
        )
    return listens


class GetScrobbles:
    """Download and update your scrobbles."""

    def __init__(self):
        # ListenBrainz asks for at most one request per second from clients without a token
        self.pause_duration = 1.0

    def _is_near_duplicate(
        self,
        conn: sqlite3.Connection,
        artist_key: str,
        album_key: str,
        track_key: str,
        timestamp: int,
    ) -> bool:
        """Check if a scrobble with the same artist+album+track exists within the duplicate window.

        Parameters
        ----------
        conn : sqlite3.Connection
            Open database connection.
        artist_key : str
            Normalized artist key.
        album_key : str
            Normalized album key.
        track_key : str
            Normalized track key.
        timestamp : int
            Unix timestamp of the scrobble.

        Returns
        -------
        bool
            True if a near-duplicate exists, False otherwise.
        """
        window_start = timestamp - DUPLICATE_WINDOW_SECONDS
        window_end = timestamp + DUPLICATE_WINDOW_SECONDS
        cursor = conn.cursor()
        cursor.execute(
            """SELECT 1 FROM musiclibrary
               WHERE artist_key = ? AND album_key = ? AND track_key = ?
               AND timestamp BETWEEN ? AND ?""",
            (artist_key, album_key, track_key, window_start, window_end),
        )
        return cursor.fetchone() is not None

    def save(self) -> None:
        """Save new scrobbles (incremental update)."""
        self.get_scrobbles()

    def full_update(self) -> None:
        """Full update of scrobbles."""
        self.get_scrobbles(full=True)

    def get_latest_timestamp(self) -> int:
        """Get the most recent timestamp from the database."""
        with sqlite3.connect(DB_NAME) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT MAX(timestamp) FROM musiclibrary")
            result = cursor.fetchone()[0]
        return int(result) if result else 0

    def get_scrobbles(
        self,
        limit: int = 200,
        extended: int = 0,
        page: int = 1,
        pages: int = 0,
        *,
        full: bool = False,
    ) -> int:
        """Get scrobbles via the ListenBrainz API.

        Returns the number of new scrobbles added.

        For incremental updates, this fetches the most recent listens and stops
        when it hits CONSECUTIVE_SCROBBLES_THRESHOLD existing ones.
        For full updates, this walks back through every page (use with caution).
        """
        user = os.environ.get("LISTENBRAINZ_USER_NAME", "")
        if not user:
            print("LISTENBRAINZ_USER_NAME is not set, cannot fetch listens")
            return 0

        # Get the latest timestamp for incremental updates
        latest_timestamp = 0
        if not full:
            latest_timestamp = self.get_latest_timestamp()
            print(f"Latest timestamp in database: {latest_timestamp}")
            if latest_timestamp > 0:
                # Convert timestamp to readable date for user info
                latest_date = datetime.datetime.fromtimestamp(latest_timestamp)
                print(f"Last scrobble: {latest_date}")

        headers = {"User-Agent": MUSICBRAINZ_USER_AGENT}
        if os.environ.get("LISTENBRAINZ_TOKEN", ""):
            headers["Authorization"] = f"Token {os.environ['LISTENBRAINZ_TOKEN']}"

        url = f"{LISTENBRAINZ_API_URL.format(quote(user, safe=''))}?count={min(limit, 300)}"
        new_scrobbles_count = 0
        consecutive_old_scrobbles = 0
        page_num = 0

        while url:
            page_num += 1
            print(f"Page {page_num}", end="\r")
            payload = None
            listens = []
            last_error: Exception | None = None
            for attempt in range(3):
                try:
                    response = requests.get(url, headers=headers, timeout=30)
                    response.raise_for_status()
                    payload = response.json()
                    listens = parse_lb_listens(payload)
                    last_error = None
                    break
                except Exception as e:
                    last_error = e
                    _time.sleep(5 * (attempt + 1))
            if last_error is not None:
                print(f"\nError fetching page {page_num} after retries: {last_error}")
                break

            page_new_count = 0
            with sqlite3.connect(DB_NAME) as conn:
                cursor = conn.cursor()
                for listen in listens:
                    scrobble_timestamp = listen["timestamp"]

                    if scrobble_timestamp < MINIMUM_VALID_TIMESTAMP:
                        print(
                            f"\nSkipping scrobble with corrupt timestamp {scrobble_timestamp} "
                            f"({listen['artist']} - {listen['track']})"
                        )
                        continue

                    # Check if this exact scrobble already exists (always check, don't assume based on timestamp)
                    cursor.execute(
                        "SELECT 1 FROM musiclibrary WHERE timestamp = ?",
                        (scrobble_timestamp,),
                    )
                    if cursor.fetchone():
                        # This scrobble exists, but continue checking others (don't skip based on timestamp alone)
                        consecutive_old_scrobbles += 1
                        # Only stop after many consecutive existing scrobbles AND we're past our latest timestamp
                        if (
                            consecutive_old_scrobbles >= CONSECUTIVE_SCROBBLES_THRESHOLD
                            and not full
                            and latest_timestamp > 0
                            and scrobble_timestamp <= latest_timestamp
                        ):
                            print(
                                f"\nFound {consecutive_old_scrobbles} consecutive existing scrobbles beyond latest timestamp, stopping"
                            )
                            return new_scrobbles_count
                        continue

                    # Extract scrobble data
                    artist_raw = clean_artist_name(listen["artist"])
                    album_raw = listen["album"]
                    track_raw = listen["track"]
                    artist_key = normalize_name(artist_raw, "artist")
                    album_key = normalize_name(album_raw or "", "album")
                    track_key = normalize_name(track_raw, "track")

                    # Check for near-duplicate scrobbles (same artist+album+track within time window)
                    if self._is_near_duplicate(
                        conn, artist_key, album_key, track_key, scrobble_timestamp
                    ):
                        consecutive_old_scrobbles += 1
                        continue

                    # Reset consecutive counter when we find a truly new scrobble
                    consecutive_old_scrobbles = 0

                    # Insert new scrobble
                    try:
                        cursor.execute(
                            """
                             INSERT INTO musiclibrary
                             (artist, artist_mbid, album, album_mbid, track, track_mbid, timestamp,
                              artist_key, album_key, track_key)
                             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                         """,
                            (
                                artist_raw,
                                listen["artist_mbid"],
                                album_raw,
                                listen["album_mbid"],
                                track_raw,
                                listen["track_mbid"],
                                scrobble_timestamp,
                                artist_key,
                                album_key,
                                track_key,
                            ),
                        )
                        conn.commit()
                        new_scrobbles_count += 1
                        page_new_count += 1
                    except sqlite3.Error as e:
                        print(f"\nDatabase error: {e}")
                        conn.rollback()

            # For incremental updates, if we found no new scrobbles on this page, likely done
            if not full and page_new_count == 0:
                print("\nNo new scrobbles found on page, likely up to date")
                break

            # ListenBrainz serves pages newest first. The payload carries no
            # paging_url, so walk back by the oldest listen on this page.
            if listens:
                oldest = min(li["timestamp"] for li in listens)
                url = (
                    f"{LISTENBRAINZ_API_URL.format(quote(user, safe=''))}"
                    f"?max_ts={oldest - 1}&count={min(limit, 300)}"
                )
            else:
                url = None
            if url:
                _time.sleep(self.pause_duration)

        print(f"\nUpdate complete! Added {new_scrobbles_count} new scrobbles.")
        return new_scrobbles_count


class CurrentStats:
    """Show stats about a given artist."""

    def listening_history_db(self, artist: str):
        """Get monthly play counts as a bar + rolling-avg chart."""
        with sqlite3.connect(DB_NAME) as conn:
            rows = conn.execute(
                """SELECT strftime('%Y-%m', timestamp, 'unixepoch') as month,
                          COUNT(*) as plays
                   FROM musiclibrary WHERE artist_key = ?
                   GROUP BY month ORDER BY month""",
                (normalize_name(artist, "artist"),),
            ).fetchall()

        if not rows:
            return go.Figure().to_dict()

        df = pd.DataFrame(rows, columns=["month", "plays"])
        df["month_dt"] = pd.to_datetime(df["month"])
        df["rolling3"] = df["plays"].rolling(3, center=True, min_periods=1).mean()
        months = df["month_dt"].dt.strftime("%Y-%m-%dT%H:%M:%S").tolist()

        max_dt = df["month_dt"].max()
        initial_start = max_dt - pd.DateOffset(years=3)

        fig = go.Figure()
        fig.add_trace(
            go.Bar(
                x=months,
                y=df["plays"].tolist(),
                name="Monthly plays",
                marker_color="#1f6feb",
                marker_opacity=0.6,
                hovertemplate="%{y} plays<extra></extra>",
            )
        )
        fig.add_trace(
            go.Scatter(
                x=months,
                y=df["rolling3"].round(1).tolist(),
                name="3-month avg",
                mode="lines",
                line=dict(color="#f78166", width=2),
                hovertemplate="%{y:.1f} avg<extra></extra>",
            )
        )
        fig.update_layout(
            paper_bgcolor="#161b22",
            plot_bgcolor="#161b22",
            font=dict(color="#f0f6fc"),
            legend=dict(bgcolor="#0d1117", bordercolor="#30363d", borderwidth=1),
            bargap=0.1,
            hovermode="x unified",
            margin=dict(t=10),
            xaxis=dict(
                gridcolor="#30363d",
                color="#f0f6fc",
                range=[initial_start.strftime("%Y-%m-%d"), max_dt.strftime("%Y-%m-%d")],
                rangeslider=dict(
                    visible=True,
                    bgcolor="#0d1117",
                    bordercolor="#30363d",
                    borderwidth=1,
                    thickness=0.3,
                ),
                rangeselector=dict(
                    buttons=[
                        dict(count=1, label="1y", step="year", stepmode="backward"),
                        dict(count=3, label="3y", step="year", stepmode="backward"),
                        dict(count=5, label="5y", step="year", stepmode="backward"),
                        dict(step="all", label="All"),
                    ],
                    bgcolor="#161b22",
                    activecolor="#238636",
                    bordercolor="#30363d",
                    borderwidth=1,
                    font=dict(color="#f0f6fc"),
                ),
            ),
            yaxis=dict(gridcolor="#30363d", color="#f0f6fc", title="Plays"),
        )
        return fig.to_dict()

    def top_songs(self, artist: str):
        """Get the top songs of an artist as a bar plot."""
        with sqlite3.connect(DB_NAME) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT track FROM musiclibrary WHERE artist = ?", (artist,))
            tracks = [row[0] for row in cursor.fetchall()]

        songs = OrderedDict(Counter(tracks).most_common())
        unique_songs = list(songs.keys())[::-1]
        song_counts = list(songs.values())[::-1]
        length = max(len(unique_songs) * 30, 100)

        fig = px.bar(
            x=song_counts,
            y=unique_songs,
            orientation="h",
            title="Top songs",
            height=length,
        )
        fig.update_layout(
            title_x=0.5,
            xaxis_title="Count",
            yaxis_title="Track",
            showlegend=True,
            title_font_family="Open Sans",
            title_font_size=25,
            paper_bgcolor="#161b22",
            plot_bgcolor="#161b22",
            font=dict(color="#f0f6fc"),
            xaxis=dict(gridcolor="#30363d", color="#f0f6fc"),
            yaxis=dict(gridcolor="#30363d", color="#f0f6fc"),
        )

        # Convert to plain dict without binary encoding
        fig_dict = fig.to_dict()
        fig_dict["data"][0]["x"] = song_counts
        fig_dict["data"][0]["y"] = unique_songs
        return fig_dict


def get_now_playing() -> dict[str, str] | None:
    """Return the track that plays now, cached for a few seconds.

    Returns
    -------
    dict[str, str] | None
        Artist, title and album of the current track, or None.
    """
    cached = _now_playing_cache.get("track")
    expires_at = _now_playing_cache.get("expires_at", 0)
    if isinstance(expires_at, float) and _time.time() < expires_at:
        return cached if isinstance(cached, dict) else None

    current_track = None
    try:
        user = os.environ.get("LISTENBRAINZ_USER_NAME", "")
        if user:
            resp = requests.get(
                f"https://api.listenbrainz.org/1/user/{quote(user, safe='')}/playing-now",
                headers={"User-Agent": MUSICBRAINZ_USER_AGENT},
                timeout=30,
            )
            resp.raise_for_status()
            listens = (resp.json().get("payload") or {}).get("listens") or []
            if listens:
                meta = listens[0].get("track_metadata") or {}
                current_track = {
                    "artist": meta.get("artist_name") or "Unknown",
                    "title": meta.get("track_name") or "Unknown",
                    "album": meta.get("release_name") or "Unknown",
                }
    except Exception as e:
        print(f"Error fetching now playing: {e}")

    _now_playing_cache["track"] = current_track
    _now_playing_cache["expires_at"] = _time.time() + NOW_PLAYING_CACHE_SECONDS
    return current_track


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    """Display main dashboard page."""
    # get_now_playing does blocking I/O; keep it off the event loop
    current_track = await run_in_threadpool(get_now_playing)
    return templates.TemplateResponse(
        request, "index.html", {"current_track": current_track}
    )


@app.get("/artist/{artist_name:path}", response_class=HTMLResponse)
async def artist_stats(
    request: Request, artist_name: str, background_tasks: BackgroundTasks
):
    """Artist statistics page."""
    stats = CurrentStats()

    artist_key = normalize_name(artist_name, "artist")
    with sqlite3.connect(DB_NAME) as conn:
        _canonical = conn.execute(
            "SELECT artist FROM musiclibrary WHERE artist_key = ? "
            "GROUP BY artist ORDER BY COUNT(*) DESC LIMIT 1",
            (artist_key,),
        ).fetchone()
    artist_name = _canonical[0] if _canonical else artist_name

    # Get listening history (already returns plain dict)
    history_json = json.dumps(stats.listening_history_db(artist_name))

    # Get basic artist stats and duration data
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()

        cursor.execute(
            "SELECT COUNT(*) FROM musiclibrary WHERE artist_key = ?", (artist_key,)
        )
        total_plays = cursor.fetchone()[0]

        cursor.execute(
            "SELECT COUNT(DISTINCT track_key) FROM musiclibrary WHERE artist_key = ?",
            (artist_key,),
        )
        unique_tracks = cursor.fetchone()[0]

        cursor.execute(
            "SELECT COUNT(DISTINCT album_key) FROM musiclibrary WHERE artist_key = ? AND album_key != ''",
            (artist_key,),
        )
        unique_albums = cursor.fetchone()[0]

        first_heard_ts = cursor.execute(
            "SELECT MIN(timestamp) FROM musiclibrary WHERE artist_key = ?",
            (artist_key,),
        ).fetchone()[0]
        first_heard = (
            datetime.datetime.fromtimestamp(first_heard_ts).strftime("%-d %B %Y")
            if first_heard_ts
            else None
        )

        # Get per-track play counts and durations
        cursor.execute(
            """
            SELECT m.track, COUNT(*) as plays, MAX(m.track_mbid) as mbid, td.duration_ms
            FROM musiclibrary m
            LEFT JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
            WHERE m.artist_key = ?
            GROUP BY m.track_key
            """,
            (artist_key,),
        )
        track_rows = cursor.fetchall()

        tracks_plays = [(artist_name, row[0], row[1]) for row in track_rows]
        listening_time, known_tracks, total_unique_tracks = compute_listening_time(
            conn, tracks_plays
        )

        # Find tracks not yet attempted, plus stale NULL entries to retry
        stale_cutoff = int(_time.time()) - DURATION_RETRY_DAYS * 86_400
        cursor.execute(
            "SELECT track FROM track_durations WHERE artist = ?", (artist_name,)
        )
        cached_tracks = {row[0] for row in cursor.fetchall()}
        cursor.execute(
            "SELECT track FROM track_durations WHERE artist = ? AND duration_ms IS NULL AND fetched_at < ?",
            (artist_name, stale_cutoff),
        )
        stale_tracks = {row[0] for row in cursor.fetchall()}
        if stale_tracks:
            cursor.execute(
                f"DELETE FROM track_durations WHERE artist = ? AND track IN ({','.join('?' * len(stale_tracks))})",  # noqa: S608
                (artist_name, *stale_tracks),
            )
        missing = [
            (artist_name, row[0], row[2] or None)
            for row in track_rows
            if row[0] not in cached_tracks or row[0] in stale_tracks
        ][:10]

    if missing:
        background_tasks.add_task(_bg, fetch_and_cache_durations, missing)

    # Genre tags
    with sqlite3.connect(DB_NAME) as conn:
        genre_row = conn.execute(
            "SELECT tags, fetched_at FROM artist_genres WHERE artist = ?",
            (artist_name,),
        ).fetchone()
    if genre_row is None:
        background_tasks.add_task(_bg, fetch_and_cache_artist_genres, artist_name)
        genres: list[dict[str, object]] = []
        genres_fetched = False
    else:
        genres = json.loads(genre_row[0])
        genres_fetched = True
        if not genres and _time.time() - genre_row[1] > GENRES_RETRY_DAYS * 86_400:
            with sqlite3.connect(DB_NAME) as conn:
                conn.execute(
                    "DELETE FROM artist_genres WHERE artist = ?", (artist_name,)
                )
            background_tasks.add_task(_bg, fetch_and_cache_artist_genres, artist_name)
            genres_fetched = False

    # Artist metadata (bio + similar artists)
    with sqlite3.connect(DB_NAME) as conn:
        meta_row = conn.execute(
            "SELECT bio, similar_artists, fetched_at FROM artist_metadata WHERE artist = ?",
            (artist_name,),
        ).fetchone()
    if meta_row is None:
        background_tasks.add_task(_bg, fetch_and_cache_artist_metadata, artist_name)
        artist_bio: str | None = None
        artist_similar: list[dict[str, object]] = []
        artist_metadata_fetched = False
    else:
        artist_bio = meta_row[0]
        artist_similar = json.loads(meta_row[1]) if meta_row[1] else []
        artist_metadata_fetched = True
        if (
            not artist_bio
            and not artist_similar
            and _time.time() - meta_row[2] > METADATA_RETRY_DAYS * 86_400
        ):
            with sqlite3.connect(DB_NAME) as conn:
                conn.execute(
                    "DELETE FROM artist_metadata WHERE artist = ?", (artist_name,)
                )
            background_tasks.add_task(_bg, fetch_and_cache_artist_metadata, artist_name)
            artist_metadata_fetched = False

    return templates.TemplateResponse(
        request,
        "artist.html",
        {
            "artist_name": artist_name,
            "total_plays": total_plays,
            "unique_tracks": unique_tracks,
            "unique_albums": unique_albums,
            "history_chart": history_json,
            "listening_time": listening_time,
            "known_tracks": known_tracks,
            "total_unique_tracks": total_unique_tracks,
            "genres": genres,
            "genres_fetched": genres_fetched,
            "first_heard": first_heard,
            "bio": artist_bio,
            "similar_artists": artist_similar,
            "artist_metadata_fetched": artist_metadata_fetched,
        },
    )


@app.get("/top-artists")
async def top_artists():
    """Get top artists data (JSON for backwards compatibility)."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                COUNT(*) AS plays
            FROM musiclibrary m
            GROUP BY m.artist_key
            ORDER BY plays DESC
            LIMIT 50
        """)
        result = cursor.fetchall()

    artists = [{"artist": row[0], "plays": row[1]} for row in result]
    return {"artists": artists}


@app.get("/html/top-artists", response_class=HTMLResponse)
async def top_artists_html(request: Request):
    """Get top artists as HTML fragment for HTMX."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                COUNT(*) AS plays
            FROM musiclibrary m
            GROUP BY m.artist_key
            ORDER BY plays DESC
            LIMIT 50
        """)
        result = cursor.fetchall()

    artists = [{"artist": row[0], "plays": row[1]} for row in result]
    return templates.TemplateResponse(
        request, "_top_artists_list.html", {"artists": artists}
    )


@app.get("/html/top-albums", response_class=HTMLResponse)
async def top_albums_html(request: Request):
    """Get top albums as HTML fragment for HTMX."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                (SELECT m2.album FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key AND m2.album_key = m.album_key
                 GROUP BY m2.album ORDER BY COUNT(*) DESC LIMIT 1) AS album,
                COUNT(*) AS plays
            FROM musiclibrary m
            WHERE m.album_key != ''
            GROUP BY m.artist_key, m.album_key
            ORDER BY plays DESC
            LIMIT 50
        """)
        result = cursor.fetchall()

    albums = [{"artist": row[0], "album": row[1], "plays": row[2]} for row in result]
    return templates.TemplateResponse(
        request, "_top_albums_list.html", {"albums": albums}
    )


@app.get("/html/top-songs", response_class=HTMLResponse)
async def top_songs_html(request: Request):
    """Get top songs as HTML fragment for HTMX."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                (SELECT m2.track FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key AND m2.track_key = m.track_key
                 GROUP BY m2.track ORDER BY COUNT(*) DESC LIMIT 1) AS track,
                COUNT(*) AS plays
            FROM musiclibrary m
            GROUP BY m.artist_key, m.track_key
            ORDER BY plays DESC
            LIMIT 50
        """)
        result = cursor.fetchall()

    songs = [{"artist": row[0], "track": row[1], "plays": row[2]} for row in result]
    return templates.TemplateResponse(request, "_top_songs_list.html", {"songs": songs})


@app.get("/charts/listening-timeline")
async def listening_timeline(
    time_range: str = Query("year", alias="range", pattern="^(year|all)$"),
) -> dict:
    """Generate listening timeline chart.

    Parameters
    ----------
    time_range : str
        "year" (default) for past 365 days, "all" for full history.
        Passed as query param ``range``.

    Returns
    -------
    dict
        Plotly figure as a dictionary with ``data`` and ``layout`` keys.
    """
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()

        if time_range == "all":
            cursor.execute("""
                SELECT DATE(timestamp, 'unixepoch') as date, COUNT(*) as plays
                FROM musiclibrary
                GROUP BY date
                ORDER BY date ASC
            """)
        else:
            cursor.execute("""
                SELECT DATE(timestamp, 'unixepoch') as date, COUNT(*) as plays
                FROM musiclibrary
                WHERE timestamp >= strftime('%s', 'now', '-365 days')
                GROUP BY date
                ORDER BY date ASC
            """)
        result = cursor.fetchall()

    df = pd.DataFrame(result, columns=["date", "plays"])
    df["date"] = pd.to_datetime(df["date"])
    df["rolling7"] = df["plays"].rolling(7, center=True, min_periods=1).mean()

    dates = df["date"].dt.strftime("%Y-%m-%dT%H:%M:%S").tolist()

    fig = go.Figure()

    fig.add_trace(
        go.Bar(
            x=dates,
            y=df["plays"].tolist(),
            name="Daily plays",
            marker_color="#1f6feb",
            marker_opacity=0.6,
            hovertemplate="%{y} scrobbles<extra></extra>",
        )
    )

    fig.add_trace(
        go.Scatter(
            x=dates,
            y=df["rolling7"].round(1).tolist(),
            name="7-day avg",
            mode="lines",
            line=dict(color="#f78166", width=2),
            hovertemplate="%{y} avg<extra></extra>",
        )
    )

    if len(df) > 0:
        peak_idx = int(df["plays"].idxmax())
        peak_date = dates[peak_idx]
        peak_val = int(df["plays"].iloc[peak_idx])
        fig.add_annotation(
            x=peak_date,
            y=peak_val,
            text=f"Peak: {peak_val}",
            showarrow=True,
            arrowhead=2,
            arrowcolor="#f0f6fc",
            arrowwidth=1.5,
            ax=0,
            ay=-36,
            font=dict(color="#f0f6fc", size=12),
            bgcolor="#30363d",
            bordercolor="#58a6ff",
            borderwidth=1,
            borderpad=4,
        )

    # Calculate initial view range (last 30 days)
    if len(df) > 0:
        max_date = df["date"].max()
        min_date = df["date"].min()
        initial_end = max_date
        initial_start = max_date - pd.Timedelta(days=90)
        initial_start = max(initial_start, min_date)
    else:
        initial_start = initial_end = None

    fig.update_layout(
        title="Daily Listening Activity (All Time)"
        if time_range == "all"
        else "Daily Listening Activity (Last 365 Days)",
        xaxis_title="Date",
        yaxis_title="Number of Scrobbles",
        paper_bgcolor="#161b22",
        plot_bgcolor="#161b22",
        font=dict(color="#f0f6fc"),
        legend=dict(
            bgcolor="#0d1117",
            bordercolor="#30363d",
            borderwidth=1,
            font=dict(color="#f0f6fc"),
        ),
        bargap=0.1,
        xaxis=dict(
            gridcolor="#30363d",
            color="#f0f6fc",
            range=[initial_start, initial_end] if initial_start else None,
            rangeslider=dict(
                visible=True,
                bgcolor="#0d1117",
                bordercolor="#30363d",
                borderwidth=1,
                thickness=0.4,
            ),
            rangeselector=dict(
                buttons=[
                    dict(count=7, label="1w", step="day", stepmode="backward"),
                    dict(count=14, label="2w", step="day", stepmode="backward"),
                    dict(count=1, label="1m", step="month", stepmode="backward"),
                    dict(count=3, label="3m", step="month", stepmode="backward"),
                    dict(count=6, label="6m", step="month", stepmode="backward"),
                    dict(step="all", label="All"),
                ],
                bgcolor="#161b22",
                activecolor="#238636",
                bordercolor="#30363d",
                borderwidth=1,
                font=dict(color="#f0f6fc"),
            ),
        ),
        yaxis=dict(gridcolor="#30363d", color="#f0f6fc"),
        hovermode="x unified",
    )

    return fig.to_dict()


@app.get("/recent-stats")
async def recent_stats():
    """Get top artists, albums, and songs from past week and month (JSON)."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()

        # Top 5 artists from past week
        cursor.execute("""
            SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                COUNT(*) AS plays
            FROM musiclibrary m
            WHERE m.timestamp >= strftime('%s', 'now', '-7 days')
            GROUP BY m.artist_key
            ORDER BY plays DESC
            LIMIT 5
        """)
        week_artists = [
            {"artist": row[0], "plays": row[1]} for row in cursor.fetchall()
        ]

        # Top 5 albums from past week
        cursor.execute("""
            SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                (SELECT m2.album FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key AND m2.album_key = m.album_key
                 GROUP BY m2.album ORDER BY COUNT(*) DESC LIMIT 1) AS album,
                COUNT(*) AS plays
            FROM musiclibrary m
            WHERE m.timestamp >= strftime('%s', 'now', '-7 days')
                AND m.album_key != ''
            GROUP BY m.artist_key, m.album_key
            ORDER BY plays DESC
            LIMIT 5
        """)
        week_albums = [
            {"artist": row[0], "album": row[1], "plays": row[2]}
            for row in cursor.fetchall()
        ]

        # Top 5 songs from past week
        cursor.execute("""
            SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                (SELECT m2.track FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key AND m2.track_key = m.track_key
                 GROUP BY m2.track ORDER BY COUNT(*) DESC LIMIT 1) AS track,
                COUNT(*) AS plays
            FROM musiclibrary m
            WHERE m.timestamp >= strftime('%s', 'now', '-7 days')
            GROUP BY m.artist_key, m.track_key
            ORDER BY plays DESC
            LIMIT 5
        """)
        week_songs = [
            {"artist": row[0], "track": row[1], "plays": row[2]}
            for row in cursor.fetchall()
        ]

        # Top 5 artists from past month
        cursor.execute("""
            SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                COUNT(*) AS plays
            FROM musiclibrary m
            WHERE m.timestamp >= strftime('%s', 'now', '-30 days')
            GROUP BY m.artist_key
            ORDER BY plays DESC
            LIMIT 5
        """)
        month_artists = [
            {"artist": row[0], "plays": row[1]} for row in cursor.fetchall()
        ]

        # Top 5 albums from past month
        cursor.execute("""
            SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                (SELECT m2.album FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key AND m2.album_key = m.album_key
                 GROUP BY m2.album ORDER BY COUNT(*) DESC LIMIT 1) AS album,
                COUNT(*) AS plays
            FROM musiclibrary m
            WHERE m.timestamp >= strftime('%s', 'now', '-30 days')
                AND m.album_key != ''
            GROUP BY m.artist_key, m.album_key
            ORDER BY plays DESC
            LIMIT 5
        """)
        month_albums = [
            {"artist": row[0], "album": row[1], "plays": row[2]}
            for row in cursor.fetchall()
        ]

        # Top 5 songs from past month
        cursor.execute("""
            SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                (SELECT m2.track FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key AND m2.track_key = m.track_key
                 GROUP BY m2.track ORDER BY COUNT(*) DESC LIMIT 1) AS track,
                COUNT(*) AS plays
            FROM musiclibrary m
            WHERE m.timestamp >= strftime('%s', 'now', '-30 days')
            GROUP BY m.artist_key, m.track_key
            ORDER BY plays DESC
            LIMIT 5
        """)
        month_songs = [
            {"artist": row[0], "track": row[1], "plays": row[2]}
            for row in cursor.fetchall()
        ]

    return {
        "week_artists": week_artists,
        "week_albums": week_albums,
        "week_songs": week_songs,
        "month_artists": month_artists,
        "month_albums": month_albums,
        "month_songs": month_songs,
    }


@app.get("/html/on-this-day", response_class=HTMLResponse)
async def on_this_day():
    """Artists listened to on today's date in previous years."""
    with sqlite3.connect(DB_NAME) as conn:
        rows = conn.execute(
            """SELECT strftime('%Y', m.timestamp, 'unixepoch') as year,
                    (SELECT m2.artist FROM musiclibrary m2
                     WHERE m2.artist_key = m.artist_key
                     GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                    COUNT(*) as plays
               FROM musiclibrary m
               WHERE strftime('%m-%d', m.timestamp, 'unixepoch') = strftime('%m-%d', 'now')
                 AND strftime('%Y', m.timestamp, 'unixepoch') != strftime('%Y', 'now')
               GROUP BY year, m.artist_key
               ORDER BY year DESC, plays DESC"""
        ).fetchall()

    today = datetime.date.today()
    by_year: dict[str, list[dict[str, object]]] = {}
    for year, artist, plays in rows:
        by_year.setdefault(year, []).append({"artist": artist, "plays": plays})

    if not by_year:
        return HTMLResponse(
            '<p class="text-muted">No data for this day in previous years yet.</p>'
        )

    parts: list[str] = []
    for year, artists in by_year.items():
        ago = today.year - int(year)
        label = f"{ago} year{'s' if ago != 1 else ''} ago"
        parts.append(
            f'<div class="mb-2"><span class="text-muted small me-2">{label} ({year})</span>'
        )
        for entry in artists[:5]:
            artist = str(entry["artist"])
            plays = entry["plays"]
            parts.append(
                f'<a href="/artist/{quote(artist)}" '
                f'class="badge text-decoration-none me-1" '
                f'style="background-color:var(--card-bg);color:var(--text-primary);'
                f'border:1px solid var(--border-color);font-size:0.8rem;padding:0.3em 0.6em" '
                f'title="{plays} plays">{artist}'
                f'<span class="ms-1 text-muted" style="font-size:0.75em">{plays}</span></a>'
            )
        parts.append("</div>")

    return HTMLResponse("".join(parts))


class _StreakEntry(TypedDict):
    start: datetime.date
    end: datetime.date
    length: int


def _streak_history(conn: sqlite3.Connection) -> list[_StreakEntry]:
    """Return all streaks of 3+ days, sorted by length descending.

    Parameters
    ----------
    conn : sqlite3.Connection
        Open database connection.

    Returns
    -------
    list[_StreakEntry]
        Each entry has keys: start, end, length (int days).
    """
    rows = conn.execute(
        "SELECT DISTINCT DATE(timestamp, 'unixepoch') FROM musiclibrary ORDER BY 1"
    ).fetchall()
    if not rows:
        return []
    dates = [datetime.date.fromisoformat(r[0]) for r in rows]
    streaks: list[_StreakEntry] = []
    start = dates[0]
    run = 1
    MIN_STREAK = 3
    for i in range(1, len(dates)):
        if (dates[i] - dates[i - 1]).days == 1:
            run += 1
        else:
            if run >= MIN_STREAK:
                streaks.append({"start": start, "end": dates[i - 1], "length": run})
            start = dates[i]
            run = 1
    if run >= MIN_STREAK:
        streaks.append({"start": start, "end": dates[-1], "length": run})
    return sorted(streaks, key=lambda s: s["length"], reverse=True)[:10]


@app.get("/html/streak-history", response_class=HTMLResponse)
async def streak_history_html():
    """Top 10 longest listening streaks as an HTML visual."""
    with sqlite3.connect(DB_NAME) as conn:
        streaks = _streak_history(conn)

    if not streaks:
        return HTMLResponse('<p class="text-muted">No streak data yet.</p>')

    max_len = streaks[0]["length"]
    parts: list[str] = [
        '<div style="font-size:0.85rem;display:grid;'
        "grid-template-columns:1fr auto auto;"
        'align-items:center;gap:0.35rem 0.75rem">'
    ]
    for s in streaks:
        length = s["length"]
        start = s["start"]
        end = s["end"]
        pct = round(length / max_len * 100)
        date_label = f"{start.strftime('%-d %b %Y')} – {end.strftime('%-d %b %Y')}"
        parts.append(
            f'<div class="bar-chart-track">'
            f'<div class="bar-chart-fill" style="width:{pct}%;background:#238636"></div>'
            f"</div>"
            f'<span style="white-space:nowrap;color:#f0f6fc;text-align:right">'
            f"<strong>{length}</strong> days</span>"
            f'<span class="text-muted" style="white-space:nowrap">{date_label}</span>'
        )
    parts.append("</div>")
    return HTMLResponse("".join(parts))


@app.get("/html/lost-artists", response_class=HTMLResponse)
async def lost_artists_html():
    """Artists with 20+ plays not heard in the last 2 years."""
    with sqlite3.connect(DB_NAME) as conn:
        rows = conn.execute(
            """SELECT
                    (SELECT m2.artist FROM musiclibrary m2
                     WHERE m2.artist_key = m.artist_key
                     GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                    COUNT(*) as plays,
                    MAX(m.timestamp) as last_ts
               FROM musiclibrary m
               GROUP BY m.artist_key
               HAVING plays >= 20
                  AND last_ts < CAST(strftime('%s', 'now', '-2 years') AS INTEGER)
               ORDER BY plays DESC LIMIT 50"""
        ).fetchall()

    if not rows:
        return HTMLResponse('<p class="text-muted">No lost artists found.</p>')

    max_plays = rows[0][1]
    parts: list[str] = ['<div class="d-flex flex-wrap gap-2">']
    for artist, plays, last_ts in rows:
        last_dt = datetime.datetime.fromtimestamp(last_ts)
        font_size = round(0.5 + math.log(plays + 1) / math.log(max_plays + 1) * 2.0, 2)
        opacity = min(0.45 + font_size * 0.3, 1.0)
        parts.append(
            f'<a href="/artist/{quote(artist)}" class="badge text-decoration-none" '
            f'style="background-color:var(--card-bg);color:var(--text-primary);'
            f"border:1px solid var(--border-color);font-size:{font_size}rem;"
            f'opacity:{opacity};padding:0.4em 0.7em" '
            f'title="Last heard {last_dt.strftime("%-d %b %Y")} · {plays} plays">'
            f"{artist}</a>"
        )
    parts.append("</div>")
    return HTMLResponse("".join(parts))


@app.get("/html/calendar-heatmap", response_class=HTMLResponse)
async def calendar_heatmap_html():
    """GitHub-style activity calendar as a responsive SVG."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT DATE(timestamp, 'unixepoch') as date, COUNT(*) as plays
            FROM musiclibrary
            WHERE timestamp >= strftime('%s', 'now', '-371 days')
            GROUP BY date
            ORDER BY date ASC
        """)
        result = cursor.fetchall()

    plays_by_date: dict[str, int] = {row[0]: row[1] for row in result}

    today = datetime.date.today()
    # Align to Monday-first weeks
    this_monday = today - datetime.timedelta(days=today.weekday())
    start = this_monday - datetime.timedelta(weeks=52)

    non_zero = sorted(v for v in plays_by_date.values() if v > 0)
    if non_zero:
        n = len(non_zero)
        q1 = non_zero[n // 4]
        q2 = non_zero[n // 2]
        q3 = non_zero[3 * n // 4]
    else:
        q1, q2, q3 = 1, 2, 3

    def cell_color(count: int) -> str:
        if count == 0:
            return "#161b22"
        if count <= q1:
            return "#0e4429"
        if count <= q2:
            return "#006d32"
        if count <= q3:
            return "#26a641"
        return "#39d353"

    CELL = 11
    GAP = 3
    STEP = CELL + GAP
    NUM_WEEKS = 53
    LEFT = 28
    TOP = 18

    vw = LEFT + NUM_WEEKS * STEP
    vh = TOP + 7 * STEP + 2

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vw} {vh}" '
        f'style="width:100%;height:auto;display:block;">'
    ]

    DAYS_IN_FIRST_WEEK = 7
    # Month labels
    seen: set[str] = set()
    for week in range(NUM_WEEKS):
        week_mon = start + datetime.timedelta(weeks=week)
        mk = week_mon.strftime("%Y-%m")
        if mk not in seen and week_mon.day <= DAYS_IN_FIRST_WEEK:
            seen.add(mk)
            x = LEFT + week * STEP
            parts.append(
                f'<text x="{x}" y="12" font-size="10" fill="#8b949e" font-family="sans-serif">'
                f"{week_mon.strftime('%b')}</text>"
            )

    # Day labels: Tue (index 1), Thu (index 3), Sat (index 5) — Mon is index 0
    for dow, label in [(1, "Tue"), (3, "Thu"), (5, "Sat")]:
        y = TOP + dow * STEP + CELL - 1
        parts.append(
            f'<text x="{LEFT - 4}" y="{y}" font-size="10" fill="#8b949e" '
            f'font-family="sans-serif" text-anchor="end">{label}</text>'
        )

    # Cells
    for week in range(NUM_WEEKS):
        for dow in range(7):
            day = start + datetime.timedelta(weeks=week, days=dow)
            if day > today:
                continue
            ds = day.strftime("%Y-%m-%d")
            count = plays_by_date.get(ds, 0)
            color = cell_color(count)
            x = LEFT + week * STEP
            y = TOP + dow * STEP
            noun = "scrobble" if count == 1 else "scrobbles"
            parts.append(
                f'<rect x="{x}" y="{y}" width="{CELL}" height="{CELL}" rx="2" ry="2" '
                f'fill="{color}"><title>{ds}: {count} {noun}</title></rect>'
            )

    parts.append("</svg>")
    return HTMLResponse("".join(parts))


@app.get("/html/recent-favorites", response_class=HTMLResponse)
async def recent_favorites_html(request: Request):
    """Get recent favorites as HTML fragment for HTMX."""
    # Reuse the same query logic
    stats = await recent_stats()
    return templates.TemplateResponse(request, "_recent_favorites.html", {**stats})


@app.get("/html/recent-plays", response_class=HTMLResponse)
async def recent_plays_html(request: Request):
    """Get last 30 scrobbles as an HTML fragment for HTMX."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT artist, track, timestamp
            FROM musiclibrary
            ORDER BY timestamp DESC
            LIMIT 30
        """)
        rows = cursor.fetchall()
    plays = [
        {
            "artist": row[0],
            "track": row[1],
            "relative_time": _relative_time(row[2]),
        }
        for row in rows
    ]
    return templates.TemplateResponse(request, "_recent_plays.html", {"plays": plays})


@app.get("/artist-top-songs")
async def artist_top_songs(artist: str):
    """Get top songs for a specific artist."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                (SELECT m2.track FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key AND m2.track_key = m.track_key
                 GROUP BY m2.track ORDER BY COUNT(*) DESC LIMIT 1) AS track,
                COUNT(*) as plays
            FROM musiclibrary m
            WHERE m.artist_key = ?
            GROUP BY m.track_key
            ORDER BY plays DESC
            LIMIT 100
        """,
            (normalize_name(artist, "artist"),),
        )
        result = cursor.fetchall()

    songs = [{"track": row[0], "plays": row[1]} for row in result]
    return {"songs": songs}


@app.get("/artist-top-albums")
async def artist_top_albums(artist: str):
    """Get top albums for a specific artist."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                (SELECT m2.album FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key AND m2.album_key = m.album_key
                 GROUP BY m2.album ORDER BY COUNT(*) DESC LIMIT 1) AS album,
                COUNT(*) as plays
            FROM musiclibrary m
            WHERE m.artist_key = ? AND m.album_key != ''
            GROUP BY m.artist_key, m.album_key
            ORDER BY plays DESC
            LIMIT 100
        """,
            (normalize_name(artist, "artist"),),
        )
        result = cursor.fetchall()

    albums = [{"album": row[0], "plays": row[1]} for row in result]
    return {"albums": albums}


@app.get("/album/{artist_name}/{album_name:path}", response_class=HTMLResponse)
async def album_stats(
    request: Request,
    artist_name: str,
    album_name: str,
    background_tasks: BackgroundTasks,
):
    """Album statistics page."""
    artist_key = normalize_name(artist_name, "artist")
    album_key = normalize_name(album_name, "album")
    with sqlite3.connect(DB_NAME) as conn:
        _canonical_artist = conn.execute(
            "SELECT artist FROM musiclibrary WHERE artist_key = ? "
            "GROUP BY artist ORDER BY COUNT(*) DESC LIMIT 1",
            (artist_key,),
        ).fetchone()
        _canonical_album = conn.execute(
            "SELECT album FROM musiclibrary WHERE artist_key = ? AND album_key = ? "
            "GROUP BY album ORDER BY COUNT(*) DESC LIMIT 1",
            (artist_key, album_key),
        ).fetchone()
    artist_name = _canonical_artist[0] if _canonical_artist else artist_name
    album_name = _canonical_album[0] if _canonical_album else album_name
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()

        # Get album stats
        cursor.execute(
            "SELECT COUNT(*) FROM musiclibrary WHERE artist_key = ? AND album_key = ?",
            (artist_key, album_key),
        )
        total_plays = cursor.fetchone()[0]

        cursor.execute(
            "SELECT COUNT(DISTINCT track_key) FROM musiclibrary WHERE artist_key = ? AND album_key = ?",
            (artist_key, album_key),
        )
        unique_tracks = cursor.fetchone()[0]

        # Get per-track play counts and durations for this album
        cursor.execute(
            """
            SELECT m.track, COUNT(*) as plays, MAX(m.track_mbid) as mbid, td.duration_ms
            FROM musiclibrary m
            LEFT JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
            WHERE m.artist_key = ? AND m.album_key = ?
            GROUP BY m.track_key
            """,
            (artist_key, album_key),
        )
        track_rows = cursor.fetchall()

        tracks_plays = [(artist_name, row[0], row[1]) for row in track_rows]
        listening_time, known_tracks, total_unique_tracks = compute_listening_time(
            conn, tracks_plays
        )

        first_heard_ts = cursor.execute(
            "SELECT MIN(timestamp) FROM musiclibrary WHERE artist_key = ? AND album_key = ?",
            (artist_key, album_key),
        ).fetchone()[0]
        first_heard = (
            datetime.datetime.fromtimestamp(first_heard_ts).strftime("%-d %B %Y")
            if first_heard_ts
            else None
        )

        # Best-effort album art from any cached track in this album
        art_row = cursor.execute(
            """SELECT tm.album_art_url FROM track_metadata tm
               JOIN musiclibrary m ON m.artist = tm.artist AND m.track = tm.track
               WHERE m.artist_key = ? AND m.album_key = ? AND tm.album_art_url IS NOT NULL
               LIMIT 1""",
            (artist_key, album_key),
        ).fetchone()
        album_art_url = art_row[0] if art_row else None

        stale_cutoff = int(_time.time()) - DURATION_RETRY_DAYS * 86_400
        cursor.execute(
            "SELECT track FROM track_durations WHERE artist = ?", (artist_name,)
        )
        cached_tracks = {row[0] for row in cursor.fetchall()}
        cursor.execute(
            "SELECT track FROM track_durations WHERE artist = ? AND duration_ms IS NULL AND fetched_at < ?",
            (artist_name, stale_cutoff),
        )
        stale_tracks = {row[0] for row in cursor.fetchall()}
        if stale_tracks:
            cursor.execute(
                f"DELETE FROM track_durations WHERE artist = ? AND track IN ({','.join('?' * len(stale_tracks))})",  # noqa: S608
                (artist_name, *stale_tracks),
            )
        missing = [
            (artist_name, row[0], row[2] or None)
            for row in track_rows
            if row[0] not in cached_tracks or row[0] in stale_tracks
        ]

        # Get listening history
        cursor.execute(
            """
            SELECT timestamp FROM musiclibrary
            WHERE artist_key = ? AND album_key = ?
            ORDER BY timestamp
        """,
            (artist_key, album_key),
        )
        timestamps = [row[0] for row in cursor.fetchall()]

    dates = [datetime.datetime.fromtimestamp(int(ts)) for ts in timestamps]
    counts = list(range(1, len(dates) + 1))

    df = pd.DataFrame({"date": dates, "count": counts})
    fig = px.line(df, x="date", y="count", title="Listening history")
    fig.update_layout(
        title_x=0.5,
        xaxis_title="Time",
        yaxis_title="Count",
        showlegend=True,
        title_font_family="Open Sans",
        title_font_size=25,
        paper_bgcolor="#161b22",
        plot_bgcolor="#161b22",
        font=dict(color="#f0f6fc"),
        xaxis=dict(gridcolor="#30363d", color="#f0f6fc"),
        yaxis=dict(gridcolor="#30363d", color="#f0f6fc"),
    )

    fig_dict = fig.to_dict()
    fig_dict["data"][0]["x"] = [d.strftime("%Y-%m-%dT%H:%M:%S") for d in dates]
    fig_dict["data"][0]["y"] = counts
    history_json = json.dumps(fig_dict)

    if missing:
        background_tasks.add_task(_bg, fetch_and_cache_durations, missing)

    return templates.TemplateResponse(
        request,
        "album.html",
        {
            "artist_name": artist_name,
            "album_name": album_name,
            "total_plays": total_plays,
            "unique_tracks": unique_tracks,
            "history_chart": history_json,
            "listening_time": listening_time,
            "known_tracks": known_tracks,
            "total_unique_tracks": total_unique_tracks,
            "first_heard": first_heard,
            "album_art_url": album_art_url,
        },
    )


@app.get("/song/{artist_name}/{track_name:path}", response_class=HTMLResponse)
async def song_stats(
    request: Request,
    artist_name: str,
    track_name: str,
    background_tasks: BackgroundTasks,
):
    """Song statistics page."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()

        # Get song stats
        cursor.execute(
            "SELECT COUNT(*) FROM musiclibrary WHERE artist = ? AND track = ?",
            (artist_name, track_name),
        )
        total_plays = cursor.fetchone()[0]

        cursor.execute(
            """
            SELECT COUNT(DISTINCT album) FROM musiclibrary
            WHERE artist = ? AND track = ? AND album != ''
        """,
            (artist_name, track_name),
        )
        unique_albums = cursor.fetchone()[0]

        first_heard_ts = cursor.execute(
            "SELECT MIN(timestamp) FROM musiclibrary WHERE artist = ? AND track = ?",
            (artist_name, track_name),
        ).fetchone()[0]
        first_heard = (
            datetime.datetime.fromtimestamp(first_heard_ts).strftime("%-d %B %Y")
            if first_heard_ts
            else None
        )

        # Look up cached duration for this track
        cursor.execute(
            "SELECT duration_ms, fetched_at FROM track_durations WHERE artist = ? AND track = ?",
            (artist_name, track_name),
        )
        duration_row = cursor.fetchone()

        cursor.execute(
            "SELECT MAX(track_mbid) FROM musiclibrary WHERE artist = ? AND track = ?",
            (artist_name, track_name),
        )
        mbid_row = cursor.fetchone()
        mbid = mbid_row[0] if mbid_row else None

        if duration_row is None:
            # Not yet fetched — schedule background fetch
            background_tasks.add_task(_bg, 
                fetch_and_cache_durations, [(artist_name, track_name, mbid)]
            )
            listening_time = None
            duration_fetched = False
        elif duration_row[0]:
            listening_time = format_listening_time(duration_row[0] * total_plays)
            duration_fetched = True
        else:
            # Previously fetched but unknown — retry if stale
            listening_time = None
            duration_fetched = True
            if _time.time() - duration_row[1] > DURATION_RETRY_DAYS * 86_400:
                cursor.execute(
                    "DELETE FROM track_durations WHERE artist = ? AND track = ?",
                    (artist_name, track_name),
                )
                background_tasks.add_task(_bg, 
                    fetch_and_cache_durations, [(artist_name, track_name, mbid)]
                )

        # Lyrics: check cache, schedule background fetch if missing/stale
        lyrics_row = cursor.execute(
            "SELECT lyrics, fetched_at FROM lyrics WHERE artist = ? AND track = ?",
            (artist_name, track_name),
        ).fetchone()
        if lyrics_row is None:
            background_tasks.add_task(_bg, 
                fetch_and_cache_lyrics, artist_name, track_name
            )
            lyrics = None
            lyrics_fetched = False
        elif lyrics_row[0] is not None:
            lyrics = lyrics_row[0]
            lyrics_fetched = True
        else:
            # Previously attempted but not found — retry if stale
            lyrics = None
            lyrics_fetched = True
            if _time.time() - lyrics_row[1] > LYRICS_RETRY_DAYS * 86_400:
                cursor.execute(
                    "DELETE FROM lyrics WHERE artist = ? AND track = ?",
                    (artist_name, track_name),
                )
                background_tasks.add_task(_bg, 
                    fetch_and_cache_lyrics, artist_name, track_name
                )
                lyrics_fetched = False

        # Track metadata (release date, art, popularity, global stats)
        meta_row = cursor.execute(
            """SELECT release_date, popularity, album_art_url, global_listeners,
                      global_plays, fetched_at FROM track_metadata
               WHERE artist = ? AND track = ?""",
            (artist_name, track_name),
        ).fetchone()
        if meta_row is None:
            background_tasks.add_task(_bg, 
                fetch_and_cache_track_metadata, artist_name, track_name, mbid
            )
            track_meta: dict[str, object] | None = None
            track_meta_fetched = False
        else:
            track_meta_fetched = True
            if any(v is not None for v in meta_row[:5]):
                track_meta = {
                    "release_date": meta_row[0],
                    "popularity": meta_row[1],
                    "album_art_url": meta_row[2],
                    "global_listeners": meta_row[3],
                    "global_plays": meta_row[4],
                }
            else:
                track_meta = None
                if _time.time() - meta_row[5] > METADATA_RETRY_DAYS * 86_400:
                    cursor.execute(
                        "DELETE FROM track_metadata WHERE artist = ? AND track = ?",
                        (artist_name, track_name),
                    )
                    background_tasks.add_task(_bg, 
                        fetch_and_cache_track_metadata, artist_name, track_name, mbid
                    )
                    track_meta_fetched = False

        # Find similar recordings (variants of the same performance)
        current_duration_ms = (
            duration_row[0] if duration_row and duration_row[0] else None
        )
        track_duration = (
            format_track_duration(current_duration_ms) if current_duration_ms else None
        )
        similar_tracks = find_similar_tracks(
            conn, artist_name, track_name, current_duration_ms
        )
        combined_plays = total_plays + sum(t["plays"] for t in similar_tracks)
        combined_time = (
            format_listening_time(current_duration_ms * combined_plays)
            if current_duration_ms
            else None
        )

        # Get listening history
        cursor.execute(
            """
            SELECT timestamp FROM musiclibrary
            WHERE artist = ? AND track = ?
            ORDER BY timestamp
        """,
            (artist_name, track_name),
        )
        timestamps = [row[0] for row in cursor.fetchall()]

    dates = [datetime.datetime.fromtimestamp(int(ts)) for ts in timestamps]
    counts = list(range(1, len(dates) + 1))

    df = pd.DataFrame({"date": dates, "count": counts})
    fig = px.line(df, x="date", y="count", title="Listening history")
    fig.update_layout(
        title_x=0.5,
        xaxis_title="Time",
        yaxis_title="Count",
        showlegend=True,
        title_font_family="Open Sans",
        title_font_size=25,
        paper_bgcolor="#161b22",
        plot_bgcolor="#161b22",
        font=dict(color="#f0f6fc"),
        xaxis=dict(gridcolor="#30363d", color="#f0f6fc"),
        yaxis=dict(gridcolor="#30363d", color="#f0f6fc"),
    )

    fig_dict = fig.to_dict()
    fig_dict["data"][0]["x"] = [d.strftime("%Y-%m-%dT%H:%M:%S") for d in dates]
    fig_dict["data"][0]["y"] = counts
    history_json = json.dumps(fig_dict)

    return templates.TemplateResponse(
        request,
        "song.html",
        {
            "artist_name": artist_name,
            "track_name": track_name,
            "total_plays": total_plays,
            "unique_albums": unique_albums,
            "history_chart": history_json,
            "listening_time": listening_time,
            "duration_fetched": duration_fetched,
            "track_duration": track_duration,
            "similar_tracks": similar_tracks,
            "combined_plays": combined_plays,
            "combined_time": combined_time,
            "lyrics": lyrics,
            "lyrics_fetched": lyrics_fetched,
            "first_heard": first_heard,
            "track_meta": track_meta,
            "track_meta_fetched": track_meta_fetched,
        },
    )


@app.get("/album-tracks")
async def album_tracks(artist: str, album: str):
    """Get tracks from a specific album."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT track, COUNT(*) as plays
            FROM musiclibrary
            WHERE artist = ? AND album = ?
            GROUP BY track
            ORDER BY plays DESC
            LIMIT 100
        """,
            (artist, album),
        )
        result = cursor.fetchall()

    tracks = [{"track": row[0], "plays": row[1]} for row in result]
    return {"tracks": tracks}


@app.get("/api/search/artists")
async def search_artists(q: str = "", limit: int = 10) -> dict:
    """Search artists with fuzzy matching and Unicode normalization.

    Uses rapidfuzz for fuzzy matching and Unicode normalization for accent-insensitive search.

    Parameters
    ----------
    q : str
        Search query (minimum 2 characters)
    limit : int
        Maximum number of results to return (default: 10)

    Returns
    -------
    dict
        Dictionary with 'results' key containing list of matching artists
        Each result has: artist (name), plays (count), similarity (0-100 score)
    """
    min_query_length = 2
    if not q or len(q) < min_query_length:
        return {"results": []}

    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()

        # Get all artists with their play counts
        cursor.execute("""
            SELECT artist, COUNT(*) as plays
            FROM musiclibrary
            GROUP BY artist
        """)
        all_artists = {row[0]: row[1] for row in cursor.fetchall()}

    if not all_artists:
        return {"results": []}

    # Normalize query for accent-insensitive matching (ü -> u, é -> e, etc.)
    q_lower = q.lower()
    q_normalized = normalize_text(q_lower)

    # Combine multiple matching strategies for best results
    results_dict = {}

    # Strategy 1: Exact substring match (case-insensitive + accent-insensitive)
    for artist, plays in all_artists.items():
        artist_lower = artist.lower()
        artist_normalized = normalize_text(artist_lower)

        # Check both regular and normalized versions for maximum compatibility
        if q_lower in artist_lower or q_normalized in artist_normalized:
            # Perfect substring match gets 100 similarity
            results_dict[artist] = {
                "artist": artist,
                "plays": plays,
                "similarity": 100.0,
            }

    # Strategy 2: Fuzzy matching for artists not already matched
    remaining_artists = [a for a in all_artists.keys() if a not in results_dict]
    if remaining_artists:
        matches: list[tuple[str, float, int]] = process.extract(
            q,
            remaining_artists,
            scorer=fuzz.WRatio,  # Weighted ratio for fuzzy matches
            limit=limit * 2,
            score_cutoff=60,  # Only decent matches
        )

        for match in matches:
            artist = match[0]
            results_dict[artist] = {
                "artist": artist,
                "plays": all_artists[artist],
                "similarity": round(match[1], 1),
            }

    # Convert to list
    results = list(results_dict.values())

    # Sort by:
    # 1. Similarity score (higher is better)
    # 2. Play count (more popular is better as tiebreaker)
    results.sort(key=lambda x: (x["similarity"], x["plays"]), reverse=True)

    # Limit to requested number
    return {"results": results[:limit]}


@app.get("/api/search/all")
async def search_all(q: str = "", limit: int = 5) -> dict:
    """Search artists, albums, and tracks with substring matching.

    Parameters
    ----------
    q : str
        Search query (minimum 2 characters)
    limit : int
        Maximum results per category (default: 5)

    Returns
    -------
    dict
        Keys 'artists', 'albums', 'tracks', each a list of matching items.
    """
    min_query_length = 2
    if not q or len(q) < min_query_length:
        return {"artists": [], "albums": [], "tracks": []}

    q_lower = q.lower()
    q_norm = normalize_text(q_lower)

    with sqlite3.connect(DB_NAME) as conn:
        conn.create_function(
            "NORM", 1, lambda s: normalize_text(s.lower()) if s else ""
        )

        artist_rows = conn.execute(
            """SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                COUNT(*) as plays
               FROM musiclibrary m
               WHERE NORM(m.artist) LIKE ?
               GROUP BY m.artist_key ORDER BY plays DESC LIMIT ?""",
            (f"%{q_norm}%", limit),
        ).fetchall()

        album_rows = conn.execute(
            """SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                (SELECT m2.album FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key AND m2.album_key = m.album_key
                 GROUP BY m2.album ORDER BY COUNT(*) DESC LIMIT 1) AS album,
                COUNT(*) as plays
               FROM musiclibrary m
               WHERE m.album_key != '' AND NORM(m.album) LIKE ?
               GROUP BY m.artist_key, m.album_key ORDER BY plays DESC LIMIT ?""",
            (f"%{q_norm}%", limit),
        ).fetchall()

        track_rows = conn.execute(
            """SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                (SELECT m2.track FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key AND m2.track_key = m.track_key
                 GROUP BY m2.track ORDER BY COUNT(*) DESC LIMIT 1) AS track,
                COUNT(*) as plays
               FROM musiclibrary m
               WHERE NORM(m.track) LIKE ?
               GROUP BY m.artist_key, m.track_key ORDER BY plays DESC LIMIT ?""",
            (f"%{q_norm}%", limit),
        ).fetchall()

    return {
        "artists": [{"artist": r[0], "plays": r[1]} for r in artist_rows],
        "albums": [{"artist": r[0], "album": r[1], "plays": r[2]} for r in album_rows],
        "tracks": [{"artist": r[0], "track": r[1], "plays": r[2]} for r in track_rows],
    }


@app.get("/yearly", response_class=HTMLResponse)
async def yearly_stats(request: Request):
    """Yearly statistics page with year selector."""
    # Get available years from database
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT DISTINCT strftime('%Y', timestamp, 'unixepoch') as year
            FROM musiclibrary
            ORDER BY year DESC
        """)
        years = [row[0] for row in cursor.fetchall()]

    return templates.TemplateResponse(
        request,
        "yearly.html",
        {
            "years": years,
            "current_year": years[0] if years else None,
        },
    )


@app.get("/api/yearly/top-items")
async def yearly_top_items(year: int, limit: int = 20):
    """Get top songs, albums, and artists for a specific year."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()

        # Top songs
        cursor.execute(
            """
            SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                (SELECT m2.track FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key AND m2.track_key = m.track_key
                 GROUP BY m2.track ORDER BY COUNT(*) DESC LIMIT 1) AS track,
                COUNT(*) as plays
            FROM musiclibrary m
            WHERE strftime('%Y', m.timestamp, 'unixepoch') = ?
            GROUP BY m.artist_key, m.track_key
            ORDER BY plays DESC
            LIMIT ?
        """,
            (str(year), limit),
        )
        top_songs = [
            {"artist": row[0], "track": row[1], "plays": row[2]}
            for row in cursor.fetchall()
        ]

        # Top albums
        cursor.execute(
            """
            SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                (SELECT m2.album FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key AND m2.album_key = m.album_key
                 GROUP BY m2.album ORDER BY COUNT(*) DESC LIMIT 1) AS album,
                COUNT(*) as plays
            FROM musiclibrary m
            WHERE strftime('%Y', m.timestamp, 'unixepoch') = ?
                AND m.album_key != ''
            GROUP BY m.artist_key, m.album_key
            ORDER BY plays DESC
            LIMIT ?
        """,
            (str(year), limit),
        )
        top_albums = [
            {"artist": row[0], "album": row[1], "plays": row[2]}
            for row in cursor.fetchall()
        ]

        # Top artists
        cursor.execute(
            """
            SELECT
                (SELECT m2.artist FROM musiclibrary m2
                 WHERE m2.artist_key = m.artist_key
                 GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                COUNT(*) as plays
            FROM musiclibrary m
            WHERE strftime('%Y', m.timestamp, 'unixepoch') = ?
            GROUP BY m.artist_key
            ORDER BY plays DESC
            LIMIT ?
        """,
            (str(year), limit),
        )
        top_artists = [{"artist": row[0], "plays": row[1]} for row in cursor.fetchall()]

    return {
        "songs": top_songs,
        "albums": top_albums,
        "artists": top_artists,
    }


@app.get("/html/yearly/top-items/{item_type}", response_class=HTMLResponse)
async def yearly_top_items_html(
    request: Request, item_type: str, year: int, limit: int = 20
):
    """Get top items as HTML fragment for HTMX (songs, albums, or artists)."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()

        if item_type == "songs":
            cursor.execute(
                """
                SELECT
                    (SELECT m2.artist FROM musiclibrary m2
                     WHERE m2.artist_key = m.artist_key
                     GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                    (SELECT m2.track FROM musiclibrary m2
                     WHERE m2.artist_key = m.artist_key AND m2.track_key = m.track_key
                     GROUP BY m2.track ORDER BY COUNT(*) DESC LIMIT 1) AS track,
                    COUNT(*) as plays
                FROM musiclibrary m
                WHERE strftime('%Y', m.timestamp, 'unixepoch') = ?
                GROUP BY m.artist_key, m.track_key
                ORDER BY plays DESC
                LIMIT ?
            """,
                (str(year), limit),
            )
            items = [
                {"artist": row[0], "track": row[1], "plays": row[2]}
                for row in cursor.fetchall()
            ]
        elif item_type == "albums":
            cursor.execute(
                """
                SELECT
                    (SELECT m2.artist FROM musiclibrary m2
                     WHERE m2.artist_key = m.artist_key
                     GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                    (SELECT m2.album FROM musiclibrary m2
                     WHERE m2.artist_key = m.artist_key AND m2.album_key = m.album_key
                     GROUP BY m2.album ORDER BY COUNT(*) DESC LIMIT 1) AS album,
                    COUNT(*) as plays
                FROM musiclibrary m
                WHERE strftime('%Y', m.timestamp, 'unixepoch') = ?
                    AND m.album_key != ''
                GROUP BY m.artist_key, m.album_key
                ORDER BY plays DESC
                LIMIT ?
            """,
                (str(year), limit),
            )
            items = [
                {"artist": row[0], "album": row[1], "plays": row[2]}
                for row in cursor.fetchall()
            ]
        elif item_type == "artists":
            cursor.execute(
                """
                SELECT
                    (SELECT m2.artist FROM musiclibrary m2
                     WHERE m2.artist_key = m.artist_key
                     GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) AS artist,
                    COUNT(*) as plays
                FROM musiclibrary m
                WHERE strftime('%Y', m.timestamp, 'unixepoch') = ?
                GROUP BY m.artist_key
                ORDER BY plays DESC
                LIMIT ?
            """,
                (str(year), limit),
            )
            items = [{"artist": row[0], "plays": row[1]} for row in cursor.fetchall()]
        else:
            return HTMLResponse(content="<p class='text-muted'>Invalid item type</p>")

    return templates.TemplateResponse(
        request,
        "_yearly_top_items.html",
        {"items": items, "item_type": item_type},
    )


@app.get("/duration-stats", response_class=HTMLResponse)
async def duration_stats_page(request: Request):
    """Duration-based statistics page."""
    return templates.TemplateResponse(request, "duration_stats.html", {})


@app.get("/compare", response_class=HTMLResponse)
async def compare_page(request: Request):
    """Artist comparison page."""
    return templates.TemplateResponse(request, "compare.html", {})


@app.get("/api/compare/artists")
async def compare_artists(artists: list[str] = Query(default=[])):  # noqa: B008
    """Return comparison stats for up to 5 artists."""
    artists = artists[:5]
    if not artists:
        return {"artists": {}}

    placeholders = ",".join("?" * len(artists))

    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()

        # Basic stats
        cursor.execute(
            f"""
            SELECT artist, COUNT(*) as plays,
                   COUNT(DISTINCT track) as unique_tracks,
                   COUNT(DISTINCT album) as unique_albums,
                   MIN(timestamp) as first_seen,
                   MAX(timestamp) as last_seen
            FROM musiclibrary
            WHERE artist IN ({placeholders})
            GROUP BY artist
        """,
            artists,
        )
        basic = {
            row[0]: {
                "plays": row[1],
                "unique_tracks": row[2],
                "unique_albums": row[3],
                "first_seen": row[4],
                "last_seen": row[5],
            }
            for row in cursor.fetchall()
        }

        # Listening time
        cursor.execute(
            f"""
            SELECT m.artist, SUM(td.duration_ms) as total_ms
            FROM musiclibrary m
            JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
            WHERE m.artist IN ({placeholders}) AND td.duration_ms IS NOT NULL
            GROUP BY m.artist
        """,
            artists,
        )
        listening_times = {row[0]: row[1] for row in cursor.fetchall()}

        # Avg track length
        cursor.execute(
            f"""
            SELECT m.artist, AVG(td.duration_ms) as avg_ms
            FROM musiclibrary m
            JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
            WHERE m.artist IN ({placeholders}) AND td.duration_ms IS NOT NULL
            GROUP BY m.artist
        """,
            artists,
        )
        avg_lengths = {row[0]: row[1] for row in cursor.fetchall()}

        # Top track per artist
        cursor.execute(
            f"""
            SELECT artist, track, COUNT(*) as plays
            FROM musiclibrary
            WHERE artist IN ({placeholders})
            GROUP BY artist, track
            ORDER BY plays DESC
        """,
            artists,
        )
        top_tracks: dict[str, tuple[str, int]] = {}
        for row in cursor.fetchall():
            if row[0] not in top_tracks:
                top_tracks[row[0]] = (row[1], row[2])

    result = {}
    for artist in artists:
        if artist not in basic:
            continue
        b = basic[artist]
        total_ms = listening_times.get(artist)
        avg_ms = avg_lengths.get(artist)
        first_dt = datetime.datetime.fromtimestamp(b["first_seen"], tz=datetime.UTC)
        last_dt = datetime.datetime.fromtimestamp(b["last_seen"], tz=datetime.UTC)
        top_track, top_track_plays = top_tracks.get(artist, ("—", 0))
        result[artist] = {
            "plays": b["plays"],
            "unique_tracks": b["unique_tracks"],
            "unique_albums": b["unique_albums"],
            "listening_time": format_listening_time(total_ms) if total_ms else "—",
            "avg_track_length": format_track_duration(int(avg_ms)) if avg_ms else "—",
            "first_seen": first_dt.strftime("%Y-%m-%d"),
            "last_seen": last_dt.strftime("%Y-%m-%d"),
            "top_track": top_track,
            "top_track_plays": top_track_plays,
        }
    return {"artists": result}


@app.get("/api/compare/artist-history")
async def compare_artist_history(artists: list[str] = Query(default=[])):  # noqa: B008
    """Return monthly play counts per artist for the comparison chart."""
    artists = artists[:5]
    if not artists:
        return {"months": [], "data": {}}

    placeholders = ",".join("?" * len(artists))

    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"""
            SELECT artist, strftime('%Y-%m', timestamp, 'unixepoch') as month, COUNT(*) as plays
            FROM musiclibrary
            WHERE artist IN ({placeholders})
            GROUP BY artist, month
            ORDER BY month
        """,
            artists,
        )
        rows = cursor.fetchall()

    # Build unified month list and per-artist series
    all_months: list[str] = sorted({row[1] for row in rows})
    raw: dict[str, dict[str, int]] = {a: {} for a in artists}
    for artist, month, plays in rows:
        raw[artist][month] = plays

    data = {artist: [raw[artist].get(m, 0) for m in all_months] for artist in artists}
    return {"months": all_months, "data": data}


@app.get("/html/duration/top-songs", response_class=HTMLResponse)
async def duration_top_songs(request: Request, limit: int = 20):
    """Top songs by total time spent listening."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT m.artist, m.track, COUNT(*) as plays, SUM(td.duration_ms) as total_ms
            FROM musiclibrary m
            JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
            WHERE td.duration_ms IS NOT NULL
            GROUP BY m.artist, m.track
            ORDER BY total_ms DESC
            LIMIT ?
        """,
            (limit,),
        )
        items = [
            {
                "artist": row[0],
                "track": row[1],
                "plays": row[2],
                "time": format_listening_time(row[3]),
                "raw_ms": row[3],
            }
            for row in cursor.fetchall()
        ]
    return templates.TemplateResponse(
        request,
        "_duration_top_items.html",
        {"items": items, "item_type": "songs"},
    )


@app.get("/html/duration/top-albums", response_class=HTMLResponse)
async def duration_top_albums(request: Request, limit: int = 20):
    """Top albums by total time spent listening."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT m.artist, m.album, COUNT(*) as plays, SUM(td.duration_ms) as total_ms
            FROM musiclibrary m
            JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
            WHERE td.duration_ms IS NOT NULL AND m.album != ''
            GROUP BY m.artist, m.album
            ORDER BY total_ms DESC
            LIMIT ?
        """,
            (limit,),
        )
        items = [
            {
                "artist": row[0],
                "album": row[1],
                "plays": row[2],
                "time": format_listening_time(row[3]),
                "raw_ms": row[3],
            }
            for row in cursor.fetchall()
        ]
    return templates.TemplateResponse(
        request,
        "_duration_top_items.html",
        {"items": items, "item_type": "albums"},
    )


@app.get("/html/duration/top-artists", response_class=HTMLResponse)
async def duration_top_artists(request: Request, limit: int = 20):
    """Top artists by total time spent listening."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT m.artist, COUNT(*) as plays, SUM(td.duration_ms) as total_ms
            FROM musiclibrary m
            JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
            WHERE td.duration_ms IS NOT NULL
            GROUP BY m.artist
            ORDER BY total_ms DESC
            LIMIT ?
        """,
            (limit,),
        )
        items = [
            {
                "artist": row[0],
                "plays": row[1],
                "time": format_listening_time(row[2]),
                "raw_ms": row[2],
            }
            for row in cursor.fetchall()
        ]
    return templates.TemplateResponse(
        request,
        "_duration_top_items.html",
        {"items": items, "item_type": "artists"},
    )


@app.get("/html/duration/longest-songs", response_class=HTMLResponse)
async def duration_longest_songs(
    request: Request, limit: int = 20, min_plays: int = 10
):
    """Longest songs (by track duration) with at least min_plays plays."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT td.artist, td.track, td.duration_ms, COUNT(*) as plays
            FROM track_durations td
            JOIN musiclibrary m ON m.artist = td.artist AND m.track = td.track
            WHERE td.duration_ms IS NOT NULL
            GROUP BY td.artist, td.track
            HAVING plays >= ?
            ORDER BY td.duration_ms DESC
            LIMIT ?
        """,
            (min_plays, limit),
        )
        items = [
            {
                "artist": row[0],
                "track": row[1],
                "duration": format_track_duration(row[2]),
                "plays": row[3],
            }
            for row in cursor.fetchall()
        ]
    return templates.TemplateResponse(
        request,
        "_duration_song_lengths.html",
        {"items": items, "direction": "longest"},
    )


@app.get("/html/duration/shortest-songs", response_class=HTMLResponse)
async def duration_shortest_songs(
    request: Request, limit: int = 20, min_plays: int = 10
):
    """Shortest songs (by track duration) with at least min_plays plays."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT td.artist, td.track, td.duration_ms, COUNT(*) as plays
            FROM track_durations td
            JOIN musiclibrary m ON m.artist = td.artist AND m.track = td.track
            WHERE td.duration_ms IS NOT NULL
            GROUP BY td.artist, td.track
            HAVING plays >= ?
            ORDER BY td.duration_ms ASC
            LIMIT ?
        """,
            (min_plays, limit),
        )
        items = [
            {
                "artist": row[0],
                "track": row[1],
                "duration": format_track_duration(row[2]),
                "plays": row[3],
            }
            for row in cursor.fetchall()
        ]
    return templates.TemplateResponse(
        request,
        "_duration_song_lengths.html",
        {"items": items, "direction": "shortest"},
    )


@app.get("/charts/duration/avg-over-time")
async def duration_avg_over_time_chart():
    """Average song length per month as a styled Plotly bar chart."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT strftime('%Y-%m', timestamp, 'unixepoch') as month,
                   AVG(td.duration_ms) as avg_ms
            FROM musiclibrary m
            JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
            WHERE td.duration_ms IS NOT NULL
            GROUP BY month
            ORDER BY month
        """
        )
        rows = cursor.fetchall()

    df = pd.DataFrame(rows, columns=["month", "avg_ms"])
    df["avg_seconds"] = (df["avg_ms"] / 1000).round().astype(int)
    df["month"] = pd.to_datetime(df["month"])
    df["rolling3"] = df["avg_seconds"].rolling(3, center=True, min_periods=1).mean()

    def fmt_sec(s: float) -> str:
        """Format seconds as M:SS."""
        si = int(round(s))
        return f"{si // 60}:{si % 60:02d}"

    months_str = df["month"].dt.strftime("%Y-%m-%dT%H:%M:%S").tolist()

    fig = go.Figure()

    fig.add_trace(
        go.Bar(
            x=months_str,
            y=df["avg_seconds"].tolist(),
            name="Avg duration",
            marker_color="#1f6feb",
            marker_opacity=0.6,
            customdata=[fmt_sec(s) for s in df["avg_seconds"]],
            hovertemplate="%{customdata}<extra></extra>",
        )
    )

    fig.add_trace(
        go.Scatter(
            x=months_str,
            y=df["rolling3"].round(1).tolist(),
            name="3-month avg",
            mode="lines",
            line=dict(color="#f78166", width=2),
            customdata=[fmt_sec(s) for s in df["rolling3"]],
            hovertemplate="%{customdata}<extra></extra>",
        )
    )

    if len(df) > 0:
        peak_idx = int(df["avg_seconds"].idxmax())
        peak_val = int(df["avg_seconds"].iloc[peak_idx])
        fig.add_annotation(
            x=months_str[peak_idx],
            y=peak_val,
            text=f"Peak: {fmt_sec(peak_val)}",
            showarrow=True,
            arrowhead=2,
            arrowcolor="#f0f6fc",
            arrowwidth=1.5,
            ax=0,
            ay=-36,
            font=dict(color="#f0f6fc", size=12),
            bgcolor="#30363d",
            bordercolor="#58a6ff",
            borderwidth=1,
            borderpad=4,
        )
        max_date = df["month"].max()
        initial_start = max_date - pd.DateOffset(years=5)
        initial_end = max_date
    else:
        initial_start = initial_end = None

    # Build M:SS tick labels: one per minute, spanning the actual data range
    SECONDS_PER_MINUTE = 60
    if len(df) > 0:
        tick_min = (
            int(df["avg_seconds"].min()) // SECONDS_PER_MINUTE
        ) * SECONDS_PER_MINUTE
        tick_max = (
            (int(df["avg_seconds"].max()) // SECONDS_PER_MINUTE) + 1
        ) * SECONDS_PER_MINUTE
    else:
        tick_min, tick_max = 3 * SECONDS_PER_MINUTE, 5 * SECONDS_PER_MINUTE
    tick_vals = list(range(tick_min, tick_max + 1, SECONDS_PER_MINUTE))
    tick_text = [fmt_sec(v) for v in tick_vals]

    fig.update_layout(
        title="Average Song Length Over Time",
        paper_bgcolor="#161b22",
        plot_bgcolor="#161b22",
        font=dict(color="#f0f6fc"),
        legend=dict(
            bgcolor="#0d1117",
            bordercolor="#30363d",
            borderwidth=1,
            font=dict(color="#f0f6fc"),
        ),
        bargap=0.1,
        hovermode="x unified",
        xaxis=dict(
            gridcolor="#30363d",
            color="#f0f6fc",
            range=[initial_start, initial_end] if initial_start else None,
            rangeslider=dict(
                visible=True,
                bgcolor="#0d1117",
                bordercolor="#30363d",
                borderwidth=1,
                thickness=0.25,
            ),
            rangeselector=dict(
                buttons=[
                    dict(count=1, label="1y", step="year", stepmode="backward"),
                    dict(count=2, label="2y", step="year", stepmode="backward"),
                    dict(count=5, label="5y", step="year", stepmode="backward"),
                    dict(step="all", label="All"),
                ],
                bgcolor="#161b22",
                activecolor="#238636",
                bordercolor="#30363d",
                borderwidth=1,
                font=dict(color="#f0f6fc"),
            ),
        ),
        yaxis=dict(
            gridcolor="#30363d",
            color="#f0f6fc",
            title="Duration",
            tickvals=tick_vals,
            ticktext=tick_text,
        ),
    )

    return fig.to_dict()


@app.get("/api/duration/histogram")
async def duration_histogram():
    """Distribution of song durations (bucketed by minute) across played library."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT (duration_ms / 60000) as minute_bucket,
                   COUNT(*) as unique_songs,
                   SUM(plays) as total_plays
            FROM (
                SELECT m.artist, m.track, td.duration_ms, COUNT(*) as plays
                FROM musiclibrary m
                JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
                WHERE td.duration_ms IS NOT NULL
                GROUP BY m.artist, m.track
            ) AS sub
            GROUP BY minute_bucket
            ORDER BY minute_bucket
        """
        )
        rows = cursor.fetchall()

    # Cap at 15 min, lump remainder into "15m+" bucket
    cap = 15
    bucketed: dict[int, tuple[int, int]] = {}
    overflow_songs = 0
    overflow_plays = 0
    for bucket, songs, plays in rows:
        if bucket >= cap:
            overflow_songs += songs
            overflow_plays += plays
        else:
            bucketed[bucket] = (songs, plays)

    labels = [f"{i}-{i + 1}m" for i in range(cap)]
    unique_songs = [bucketed.get(i, (0, 0))[0] for i in range(cap)]
    total_plays = [bucketed.get(i, (0, 0))[1] for i in range(cap)]
    if overflow_songs:
        labels.append(f"{cap}m+")
        unique_songs.append(overflow_songs)
        total_plays.append(overflow_plays)

    return {"buckets": labels, "unique_songs": unique_songs, "total_plays": total_plays}


@app.get("/html/duration/artists-by-length", response_class=HTMLResponse)
async def duration_artists_by_length(
    request: Request, limit: int = 20, min_plays: int = 50
):
    """Artists ranked by average track length, with at least min_plays total plays."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT m.artist, AVG(td.duration_ms) as avg_ms, COUNT(DISTINCT m.track) as unique_tracks
            FROM musiclibrary m
            JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
            WHERE td.duration_ms IS NOT NULL
            GROUP BY m.artist
            HAVING COUNT(*) >= ?
            ORDER BY avg_ms DESC
            LIMIT ?
        """,
            (min_plays, limit),
        )
        items = [
            {
                "artist": row[0],
                "avg_duration": format_track_duration(int(row[1])),
                "unique_tracks": row[2],
            }
            for row in cursor.fetchall()
        ]
    return templates.TemplateResponse(
        request,
        "_duration_artists_length.html",
        {"items": items},
    )


@app.get("/api/yearly/time-patterns-duration")
async def yearly_time_patterns_duration(year: int):
    """Get listening time in minutes by hour and day of week for a specific year."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT strftime('%H', timestamp, 'unixepoch') as hour,
                   SUM(td.duration_ms) as total_ms
            FROM musiclibrary m
            JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
            WHERE td.duration_ms IS NOT NULL
              AND strftime('%Y', timestamp, 'unixepoch') = ?
            GROUP BY hour
            ORDER BY hour
        """,
            (str(year),),
        )
        hourly_raw = {int(row[0]): row[1] / 60_000 for row in cursor.fetchall()}
        hourly_data = [round(hourly_raw.get(h, 0), 1) for h in range(24)]

        cursor.execute(
            """
            SELECT strftime('%w', timestamp, 'unixepoch') as dow,
                   SUM(td.duration_ms) as total_ms
            FROM musiclibrary m
            JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
            WHERE td.duration_ms IS NOT NULL
              AND strftime('%Y', timestamp, 'unixepoch') = ?
            GROUP BY dow
            ORDER BY dow
        """,
            (str(year),),
        )
        weekly_raw = {int(row[0]): row[1] / 60_000 for row in cursor.fetchall()}
        # strftime('%w'): 0=Sunday … 6=Saturday; reorder to Mon–Sun
        day_order = [1, 2, 3, 4, 5, 6, 0]
        day_names = [
            "Monday",
            "Tuesday",
            "Wednesday",
            "Thursday",
            "Friday",
            "Saturday",
            "Sunday",
        ]
        weekly_data = [round(weekly_raw.get(d, 0), 1) for d in day_order]

    return {"hourly": hourly_data, "weekly": weekly_data, "day_names": day_names}


@app.get("/api/yearly/time-patterns")
async def yearly_time_patterns(year: int):
    """Get listening patterns by hour and day of week for a specific year."""
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()

        # Hour of day pattern (0-23)
        cursor.execute(
            """
            SELECT strftime('%H', timestamp, 'unixepoch') as hour, COUNT(*) as plays
            FROM musiclibrary
            WHERE strftime('%Y', timestamp, 'unixepoch') = ?
            GROUP BY hour
            ORDER BY hour
        """,
            (str(year),),
        )
        hourly = {int(row[0]): row[1] for row in cursor.fetchall()}
        # Fill in missing hours with 0
        hourly_data = [hourly.get(h, 0) for h in range(24)]

        # Day of week pattern (0=Monday, 6=Sunday)
        cursor.execute(
            """
            SELECT strftime('%w', timestamp, 'unixepoch') as dow, COUNT(*) as plays
            FROM musiclibrary
            WHERE strftime('%Y', timestamp, 'unixepoch') = ?
            GROUP BY dow
            ORDER BY dow
        """,
            (str(year),),
        )
        weekly = {int(row[0]): row[1] for row in cursor.fetchall()}
        # SQLite %w: 0=Sunday, 1=Monday, ..., 6=Saturday
        # Convert to 0=Monday format
        day_names = [
            "Monday",
            "Tuesday",
            "Wednesday",
            "Thursday",
            "Friday",
            "Saturday",
            "Sunday",
        ]
        weekly_data = [
            weekly.get(1, 0),  # Monday
            weekly.get(2, 0),  # Tuesday
            weekly.get(3, 0),  # Wednesday
            weekly.get(4, 0),  # Thursday
            weekly.get(5, 0),  # Friday
            weekly.get(6, 0),  # Saturday
            weekly.get(0, 0),  # Sunday
        ]

    return {
        "hourly": hourly_data,
        "weekly": weekly_data,
        "day_names": day_names,
    }


@app.get("/api/yearly/evolution")
async def yearly_evolution(
    year: int, item_type: str = "artists", top_n: int = 5
) -> dict:
    """Get evolution of items that appeared in monthly top N throughout the year.

    Instead of tracking the top N for the entire year, this finds all items
    that were in the top N of ANY month, then shows their evolution.

    Parameters
    ----------
    year : int
        Year to analyze
    item_type : str
        One of: 'artists', 'albums', 'songs'
    top_n : int
        Number of top items per month to track (default: 5)

    Returns
    -------
    dict
        Contains dates, item names, and their play counts over time
    """
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()

        # Generate all months in the year
        all_months = [f"{year}-{month:02d}" for month in range(1, 13)]

        # Collect all unique items that appeared in top N of any month
        all_top_items = set()

        for month_str in all_months:
            if item_type == "artists":
                cursor.execute(
                    """
                    SELECT artist, COUNT(*) as plays
                    FROM musiclibrary
                    WHERE strftime('%Y-%m', timestamp, 'unixepoch') = ?
                    GROUP BY artist
                    ORDER BY plays DESC
                    LIMIT ?
                """,
                    (month_str, top_n),
                )
                month_tops = [row[0] for row in cursor.fetchall()]
            elif item_type == "albums":
                cursor.execute(
                    """
                    SELECT artist || ' - ' || album as full_album, COUNT(*) as plays
                    FROM musiclibrary
                    WHERE strftime('%Y-%m', timestamp, 'unixepoch') = ?
                        AND album != ''
                    GROUP BY artist, album
                    ORDER BY plays DESC
                    LIMIT ?
                """,
                    (month_str, top_n),
                )
                month_tops = [row[0] for row in cursor.fetchall()]
            else:  # songs
                cursor.execute(
                    """
                    SELECT artist || ' - ' || track as full_track, COUNT(*) as plays
                    FROM musiclibrary
                    WHERE strftime('%Y-%m', timestamp, 'unixepoch') = ?
                    GROUP BY artist, track
                    ORDER BY plays DESC
                    LIMIT ?
                """,
                    (month_str, top_n),
                )
                month_tops = [row[0] for row in cursor.fetchall()]

            all_top_items.update(month_tops)

        if not all_top_items:
            return {"dates": [], "items": [], "data": []}

        # Get monthly counts for each top item throughout the year
        evolution_data = {}

        for item in all_top_items:
            if item_type == "artists":
                cursor.execute(
                    """
                    SELECT strftime('%Y-%m', timestamp, 'unixepoch') as month, COUNT(*) as plays
                    FROM musiclibrary
                    WHERE strftime('%Y', timestamp, 'unixepoch') = ?
                        AND artist = ?
                    GROUP BY month
                    ORDER BY month
                """,
                    (str(year), item),
                )
            elif item_type == "albums":
                # Split back the combined name (format: "Artist - Album")
                parts = item.split(" - ", 1)
                expected_parts = 2
                if len(parts) == expected_parts:
                    artist, album = parts
                    cursor.execute(
                        """
                        SELECT strftime('%Y-%m', timestamp, 'unixepoch') as month, COUNT(*) as plays
                        FROM musiclibrary
                        WHERE strftime('%Y', timestamp, 'unixepoch') = ?
                            AND artist = ?
                            AND album = ?
                        GROUP BY month
                        ORDER BY month
                    """,
                        (str(year), artist, album),
                    )
                else:
                    continue
            else:  # songs
                # Split back the combined name (format: "Artist - Track")
                parts = item.split(" - ", 1)
                expected_parts = 2
                if len(parts) == expected_parts:
                    artist, track = parts
                    cursor.execute(
                        """
                        SELECT strftime('%Y-%m', timestamp, 'unixepoch') as month, COUNT(*) as plays
                        FROM musiclibrary
                        WHERE strftime('%Y', timestamp, 'unixepoch') = ?
                            AND artist = ?
                            AND track = ?
                        GROUP BY month
                        ORDER BY month
                    """,
                        (str(year), artist, track),
                    )
                else:
                    continue

            monthly_counts = {row[0]: row[1] for row in cursor.fetchall()}
            evolution_data[item] = monthly_counts

    # Generate all months in the year
    all_months = []
    for month in range(1, 13):
        all_months.append(f"{year}-{month:02d}")

    # Get monthly data for each item
    result_data = {}

    for item in all_top_items:
        monthly_data = [evolution_data[item].get(month, 0) for month in all_months]
        result_data[item] = monthly_data

    return {
        "dates": all_months,
        "items": list(all_top_items),
        "data": result_data,
    }


def _aggregate_genres(
    rows: list[tuple[str, int, str]], top_n: int = 20
) -> list[dict[str, object]]:
    """Aggregate genre tags weighted by play count.

    Parameters
    ----------
    rows : list[tuple[str, int, str]]
        Rows of (artist, plays, tags_json).
    top_n : int
        Number of top genres to return.

    Returns
    -------
    list[dict[str, object]]
        Dicts of {"genre": str, "score": float} sorted descending.
    """
    totals: dict[str, float] = {}
    for _artist, plays, tags_json in rows:
        for entry in json.loads(tags_json):
            tag = str(entry["tag"]).lower()
            weight = int(entry.get("weight", 1))
            totals[tag] = totals.get(tag, 0.0) + plays * (weight / 100)
    sorted_tags = sorted(totals.items(), key=lambda x: x[1], reverse=True)
    return [
        {"genre": tag, "score": round(score, 1)} for tag, score in sorted_tags[:top_n]
    ]


@app.get("/genre-stats", response_class=HTMLResponse)
async def genre_stats_page(request: Request):
    """Genre statistics page."""
    with sqlite3.connect(DB_NAME) as conn:
        years = [
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT strftime('%Y', timestamp, 'unixepoch') as year FROM musiclibrary ORDER BY year DESC"
            ).fetchall()
        ]
    return templates.TemplateResponse(request, "genre_stats.html", {"years": years})


@app.get("/html/genre/top-genres", response_class=HTMLResponse)
async def genre_top_genres(request: Request, limit: int = 20):
    """Top genres overall as HTML fragment."""
    with sqlite3.connect(DB_NAME) as conn:
        rows = conn.execute(
            """SELECT m.artist, COUNT(*) as plays, ag.tags
               FROM musiclibrary m
               JOIN artist_genres ag ON ag.artist = m.artist
               WHERE ag.tags != '[]'
               GROUP BY m.artist""",
        ).fetchall()
    genres = _aggregate_genres(rows, top_n=limit)
    return templates.TemplateResponse(request, "_genre_list.html", {"genres": genres})


@app.get("/html/genre/top-genres-year", response_class=HTMLResponse)
async def genre_top_genres_year(request: Request, year: str, limit: int = 20):
    """Top genres for a specific year as HTML fragment."""
    with sqlite3.connect(DB_NAME) as conn:
        rows = conn.execute(
            """SELECT m.artist, COUNT(*) as plays, ag.tags
               FROM musiclibrary m
               JOIN artist_genres ag ON ag.artist = m.artist
               WHERE ag.tags != '[]'
                 AND strftime('%Y', m.timestamp, 'unixepoch') = ?
               GROUP BY m.artist""",
            (year,),
        ).fetchall()
    genres = _aggregate_genres(rows, top_n=limit)
    return templates.TemplateResponse(request, "_genre_list.html", {"genres": genres})


@app.get("/charts/genre/evolution")
async def genre_evolution_chart(limit: int = 25):
    """Genre share over years as a heatmap — genres × years, color = % share."""
    with sqlite3.connect(DB_NAME) as conn:
        rows = conn.execute(
            """SELECT strftime('%Y', m.timestamp, 'unixepoch') as year,
                      m.artist, COUNT(*) as plays, ag.tags
               FROM musiclibrary m
               JOIN artist_genres ag ON ag.artist = m.artist
               WHERE ag.tags != '[]'
               GROUP BY year, m.artist
               ORDER BY year""",
        ).fetchall()

    year_totals: dict[str, dict[str, float]] = {}
    for year, _artist, plays, tags_json in rows:
        if year not in year_totals:
            year_totals[year] = {}
        for entry in json.loads(tags_json):
            tag = str(entry["tag"]).lower()
            weight = int(entry.get("weight", 1))
            year_totals[year][tag] = year_totals[year].get(tag, 0.0) + plays * (
                weight / 100
            )

    overall: dict[str, float] = {}
    for ytags in year_totals.values():
        for tag, score in ytags.items():
            overall[tag] = overall.get(tag, 0.0) + score
    top_genres = [
        g for g, _ in sorted(overall.items(), key=lambda x: x[1], reverse=True)[:limit]
    ]

    years = sorted(year_totals.keys())
    # z[row=genre][col=year], genres sorted descending so top genre is at top
    z: list[list[float]] = []
    text: list[list[str]] = []
    for genre in top_genres:
        row_z: list[float] = []
        row_t: list[str] = []
        for y in years:
            total = sum(year_totals[y].values())
            pct = (
                round(year_totals[y].get(genre, 0.0) / total * 100, 1) if total else 0.0
            )
            row_z.append(pct)
            row_t.append(f"{genre}<br>{y}: {pct}%")
        z.append(row_z)
        text.append(row_t)

    fig = go.Figure(
        go.Heatmap(
            z=z,
            x=years,
            y=top_genres,
            text=text,
            hovertemplate="%{text}<extra></extra>",
            colorscale=[
                [0.0, "#161b22"],
                [0.01, "#0d2d3a"],
                [0.15, "#0e4d6e"],
                [0.4, "#1f6feb"],
                [0.7, "#58a6ff"],
                [1.0, "#cae8ff"],
            ],
            showscale=True,
            colorbar=dict(
                title=dict(text="Share %", font=dict(color="#8b949e")),
                ticksuffix="%",
                bgcolor="#161b22",
                bordercolor="#30363d",
                borderwidth=1,
                tickfont=dict(color="#8b949e"),
                thickness=12,
                len=0.9,
            ),
            xgap=2,
            ygap=2,
            zmin=0,
        )
    )

    cell_h = 28
    fig.update_layout(
        paper_bgcolor="#161b22",
        plot_bgcolor="#161b22",
        font=dict(color="#f0f6fc"),
        height=max(300, len(top_genres) * cell_h + 80),
        margin=dict(l=120, r=80, t=20, b=40),
        xaxis=dict(
            gridcolor="#30363d",
            color="#8b949e",
            tickfont=dict(size=11),
            side="top",
        ),
        yaxis=dict(
            gridcolor="#30363d",
            color="#f0f6fc",
            tickfont=dict(size=11),
            autorange="reversed",
        ),
    )

    return fig.to_dict()


@app.get("/charts/genre/ranking")
async def genre_ranking_chart():
    """Animated bar chart race — top 10 genres per year, slider controls year."""
    with sqlite3.connect(DB_NAME) as conn:
        rows = conn.execute(
            """SELECT strftime('%Y', m.timestamp, 'unixepoch') as year,
                      m.artist, COUNT(*) as plays, ag.tags
               FROM musiclibrary m
               JOIN artist_genres ag ON ag.artist = m.artist
               WHERE ag.tags != '[]'
               GROUP BY year, m.artist
               ORDER BY year""",
        ).fetchall()

    year_totals: dict[str, dict[str, float]] = {}
    for year, _artist, plays, tags_json in rows:
        if year not in year_totals:
            year_totals[year] = {}
        for entry in json.loads(tags_json):
            tag = str(entry["tag"]).lower()
            weight = int(entry.get("weight", 1))
            year_totals[year][tag] = year_totals[year].get(tag, 0.0) + plays * (
                weight / 100
            )

    overall: dict[str, float] = {}
    for ytags in year_totals.values():
        for tag, score in ytags.items():
            overall[tag] = overall.get(tag, 0.0) + score
    # Candidate pool: top 30 overall
    candidates = [
        g for g, _ in sorted(overall.items(), key=lambda x: x[1], reverse=True)[:30]
    ]

    palette = [
        "#58a6ff",
        "#3fb950",
        "#f78166",
        "#d2a8ff",
        "#ffa657",
        "#79c0ff",
        "#56d364",
        "#ff7b72",
        "#e3b341",
        "#bc8cff",
        "#ff9bce",
        "#7ee787",
        "#ffa198",
        "#a5d6ff",
        "#f0883e",
        "#cae8ff",
        "#b3d4f5",
        "#ffdcd7",
        "#ddf4ff",
        "#d4edda",
        "#ffb3b3",
        "#b5f4a5",
        "#c5def5",
        "#ffe4c4",
        "#e2c9f5",
        "#ffd1a9",
        "#c9f0d1",
        "#f5c9e2",
        "#c9e2f5",
        "#f5f0c9",
    ]
    color_map = {g: palette[i % len(palette)] for i, g in enumerate(candidates)}

    years = sorted(year_totals.keys())
    TOP_N = 10

    def frame_data(year: str) -> tuple[list[str], list[float], list[str]]:
        """Return (genres, shares, colors) for the top N genres in a year."""
        total = sum(year_totals[year].values())
        shares = {
            g: round(year_totals[year].get(g, 0.0) / total * 100, 1) if total else 0.0
            for g in candidates
        }
        top = sorted(shares.items(), key=lambda x: x[1])[-TOP_N:]
        genres = [g for g, _ in top]
        vals = [v for _, v in top]
        colors = [color_map[g] for g in genres]
        return genres, vals, colors

    # Global x-axis max for a stable scale
    all_shares = [
        year_totals[y].get(g, 0.0) / sum(year_totals[y].values()) * 100
        for y in years
        for g in candidates
        if sum(year_totals[y].values()) > 0
    ]
    x_max = max(all_shares) * 1.18 if all_shares else 50.0

    init_genres, init_vals, init_colors = frame_data(years[-1])

    # Fixed left margin wide enough for the longest label across all frames
    # so the plot area never shifts when labels change between years
    all_frame_genres = [g for y in years for g in frame_data(y)[0]]
    left_margin = max(len(g) for g in all_frame_genres) * 7 + 16

    frames = []
    for year in years:
        genres, vals, colors = frame_data(year)
        frames.append(
            go.Frame(
                data=[
                    go.Bar(
                        orientation="h",
                        x=vals,
                        y=genres,
                        marker_color=colors,
                        text=[f"{v:.1f}%" for v in vals],
                        textposition="outside",
                        textfont=dict(color="#f0f6fc", size=11),
                        cliponaxis=False,
                    )
                ],
                layout=go.Layout(
                    yaxis=dict(categoryorder="array", categoryarray=genres),
                    title_text=f"Top 10 Genres — {year}",
                ),
                name=year,
            )
        )

    fig = go.Figure(
        data=[
            go.Bar(
                orientation="h",
                x=init_vals,
                y=init_genres,
                marker_color=init_colors,
                text=[f"{v:.1f}%" for v in init_vals],
                textposition="outside",
                textfont=dict(color="#f0f6fc", size=11),
                cliponaxis=False,
            )
        ],
        frames=frames,
    )

    fig.update_layout(
        title=f"Top 10 Genres — {years[-1]}",
        paper_bgcolor="#161b22",
        plot_bgcolor="#161b22",
        font=dict(color="#f0f6fc"),
        height=420,
        margin=dict(l=left_margin, r=60, t=60, b=80),
        xaxis=dict(
            gridcolor="#30363d",
            color="#8b949e",
            ticksuffix="%",
            range=[0, x_max],
        ),
        yaxis=dict(
            gridcolor="#30363d",
            color="#f0f6fc",
            tickfont=dict(size=12),
            categoryorder="array",
            categoryarray=init_genres,
        ),
        updatemenus=[
            dict(
                type="buttons",
                showactive=False,
                y=1.12,
                x=0,
                xanchor="left",
                buttons=[
                    dict(
                        label="▶",
                        method="animate",
                        args=[
                            None,
                            dict(
                                frame=dict(duration=900, redraw=True),
                                fromcurrent=True,
                                transition=dict(duration=500, easing="cubic-in-out"),
                            ),
                        ],
                    ),
                    dict(
                        label="⏸",
                        method="animate",
                        args=[
                            [None],
                            dict(
                                frame=dict(duration=0, redraw=False),
                                mode="immediate",
                                transition=dict(duration=0),
                            ),
                        ],
                    ),
                ],
                bgcolor="#21262d",
                bordercolor="#30363d",
                font=dict(color="#f0f6fc"),
            )
        ],
        sliders=[
            dict(
                active=len(years) - 1,
                steps=[
                    dict(
                        method="animate",
                        args=[
                            [year],
                            dict(
                                mode="immediate",
                                frame=dict(duration=400, redraw=True),
                                transition=dict(duration=300),
                            ),
                        ],
                        label=year,
                    )
                    for year in years
                ],
                x=0,
                y=0,
                len=1.0,
                currentvalue=dict(
                    prefix="Year: ",
                    font=dict(color="#f0f6fc", size=13),
                    visible=True,
                    xanchor="center",
                ),
                bgcolor="#21262d",
                bordercolor="#30363d",
                tickcolor="#30363d",
                font=dict(color="#8b949e", size=10),
                pad=dict(t=50, b=10),
            )
        ],
    )

    return fig.to_dict()


@app.get("/genre/{genre_name}", response_class=HTMLResponse)
async def genre_detail(request: Request, genre_name: str):
    """Detail page for a specific genre."""
    with sqlite3.connect(DB_NAME) as conn:
        rows = conn.execute(
            "SELECT artist, tags FROM artist_genres WHERE tags != '[]'"
        ).fetchall()

    # Find artists tagged with this genre and their tag weight
    genre_weights: dict[str, int] = {}
    for artist, tags_json in rows:
        for entry in json.loads(tags_json):
            if str(entry["tag"]).lower() == genre_name.lower():
                genre_weights[artist] = int(entry.get("weight", 1))
                break

    if not genre_weights:
        raise HTTPException(status_code=404, detail=f"Genre '{genre_name}' not found")

    artist_list = list(genre_weights.keys())
    placeholders = ",".join("?" * len(artist_list))

    with sqlite3.connect(DB_NAME) as conn:
        play_rows = conn.execute(
            f"SELECT artist, COUNT(*) as plays FROM musiclibrary WHERE artist IN ({placeholders}) GROUP BY artist",
            artist_list,
        ).fetchall()
        play_counts = {r[0]: r[1] for r in play_rows}

        top_tracks_rows = conn.execute(
            f"""SELECT artist, track, COUNT(*) as plays
                FROM musiclibrary WHERE artist IN ({placeholders})
                GROUP BY artist, track ORDER BY plays DESC LIMIT 20""",
            artist_list,
        ).fetchall()

        top_albums_rows = conn.execute(
            f"""SELECT artist, album, COUNT(*) as plays
                FROM musiclibrary WHERE artist IN ({placeholders}) AND album != ''
                GROUP BY artist, album ORDER BY plays DESC LIMIT 20""",
            artist_list,
        ).fetchall()

        monthly_rows = conn.execute(
            f"""SELECT strftime('%Y-%m', timestamp, 'unixepoch') as month, COUNT(*) as plays
                FROM musiclibrary WHERE artist IN ({placeholders})
                GROUP BY month ORDER BY month""",
            artist_list,
        ).fetchall()

    top_artists = sorted(
        [
            {
                "artist": a,
                "plays": play_counts.get(a, 0),
                "weighted": round(play_counts.get(a, 0) * genre_weights[a] / 100),
            }
            for a in genre_weights
            if play_counts.get(a, 0) > 0
        ],
        key=lambda x: x["weighted"],
        reverse=True,
    )[:20]

    return templates.TemplateResponse(
        request,
        "genre.html",
        {
            "genre": genre_name,
            "total_plays": sum(play_counts.values()),
            "total_artists": len(top_artists),
            "top_artists": top_artists,
            "top_tracks": [
                {"artist": r[0], "track": r[1], "plays": r[2]} for r in top_tracks_rows
            ],
            "top_albums": [
                {"artist": r[0], "album": r[1], "plays": r[2]} for r in top_albums_rows
            ],
            "monthly": [{"month": r[0], "plays": r[1]} for r in monthly_rows],
        },
    )


@app.get("/discovery", response_class=HTMLResponse)
async def discovery_page(request: Request):
    """Music discovery timeline — artists sorted by first scrobble date."""
    with sqlite3.connect(DB_NAME) as conn:
        rows = conn.execute(
            """SELECT artist, MIN(timestamp) as first_heard, COUNT(*) as total_plays
               FROM musiclibrary GROUP BY artist ORDER BY first_heard ASC"""
        ).fetchall()

    max_plays = max((row[2] for row in rows), default=1)

    years_data: dict[str, list[dict[str, str | float]]] = {}
    for artist, ts, plays in rows:
        dt = datetime.datetime.fromtimestamp(ts)
        year = str(dt.year)
        if year not in years_data:
            years_data[year] = []
        font_size = round(0.2 + math.log(plays + 1) / math.log(max_plays + 1) * 2.2, 2)
        years_data[year].append(
            {
                "artist": artist,
                "date": dt.strftime("%-d %b"),
                "plays": plays,
                "font_size": font_size,
            }
        )

    # Sort within each year by plays descending, then reverse years
    ordered = [
        (y, sorted(years_data[y], key=lambda e: e["plays"], reverse=True))
        for y in sorted(years_data.keys(), reverse=True)
    ]
    return templates.TemplateResponse(request, "discovery.html", {"years": ordered})


@app.get("/artist-stats", response_class=HTMLResponse)
async def artist_stats_page(request: Request):
    """Artist loyalty overview page."""
    return templates.TemplateResponse(request, "artist_stats.html", {})


@app.get("/charts/artist-loyalty")
async def artist_loyalty_chart():
    """Scatter: listening span vs total plays for top 100 artists."""
    with sqlite3.connect(DB_NAME) as conn:
        rows = conn.execute(
            """SELECT artist,
                      MIN(timestamp) as first_ts,
                      MAX(timestamp) as last_ts,
                      COUNT(*) as plays,
                      COUNT(DISTINCT track) as tracks
               FROM musiclibrary
               GROUP BY artist
               ORDER BY plays DESC
               LIMIT 100"""
        ).fetchall()

    artists, spans, plays_list, tracks_list, hover = [], [], [], [], []
    for artist, first_ts, last_ts, plays, tracks in rows:
        span = (last_ts - first_ts) / (365.25 * 86400)
        first_str = datetime.datetime.fromtimestamp(first_ts).strftime("%-d %b %Y")
        last_str = datetime.datetime.fromtimestamp(last_ts).strftime("%-d %b %Y")
        artists.append(artist)
        spans.append(round(span, 2))
        plays_list.append(plays)
        tracks_list.append(tracks)
        hover.append(
            f"<b>{artist}</b><br>{plays} plays · {tracks} tracks"
            f"<br>Span: {span:.1f} years<br>{first_str} → {last_str}"
        )

    MARKER_MIN = 6
    MARKER_MAX = 28
    max_tracks = max(tracks_list) if tracks_list else 1
    sizes = [
        round(MARKER_MIN + (t / max_tracks) * (MARKER_MAX - MARKER_MIN))
        for t in tracks_list
    ]

    fig = go.Figure(
        go.Scatter(
            x=spans,
            y=plays_list,
            mode="markers",
            text=hover,
            hovertemplate="%{text}<extra></extra>",
            marker=dict(
                size=sizes,
                color=plays_list,
                colorscale=[
                    [0.0, "#0e4429"],
                    [0.3, "#1f6feb"],
                    [0.7, "#58a6ff"],
                    [1.0, "#cae8ff"],
                ],
                showscale=True,
                colorbar=dict(
                    title=dict(text="Plays", font=dict(color="#8b949e")),
                    tickfont=dict(color="#8b949e"),
                    thickness=12,
                    bgcolor="#161b22",
                    bordercolor="#30363d",
                    borderwidth=1,
                ),
                opacity=0.85,
                line=dict(color="#30363d", width=0.5),
            ),
        )
    )
    fig.update_layout(
        paper_bgcolor="#161b22",
        plot_bgcolor="#161b22",
        font=dict(color="#f0f6fc"),
        margin=dict(t=20, l=60, r=80, b=60),
        xaxis=dict(
            gridcolor="#30363d",
            color="#f0f6fc",
            title="Listening span (years)",
            zeroline=False,
        ),
        yaxis=dict(
            gridcolor="#30363d",
            color="#f0f6fc",
            title="Total plays",
            zeroline=False,
        ),
        hovermode="closest",
    )
    return fig.to_dict()


@app.get("/charts/artist-discovery-timeline")
async def artist_discovery_timeline_chart():
    """Find new unique artists discovered per month over time."""
    with sqlite3.connect(DB_NAME) as conn:
        rows = conn.execute(
            """SELECT strftime('%Y-%m', timestamp, 'unixepoch') as month,
                      COUNT(DISTINCT artist) as unique_artists
               FROM musiclibrary
               GROUP BY month
               ORDER BY month"""
        ).fetchall()

    if not rows:
        return go.Figure().to_dict()

    months = [row[0] for row in rows]
    artist_counts = [row[1] for row in rows]

    fig = go.Figure(
        go.Scatter(
            x=months,
            y=artist_counts,
            mode="lines+markers",
            fill="tozeroy",
            line=dict(color="#f78166", width=2),
            marker=dict(size=6, color="#f78166"),
            fillcolor="rgba(247, 129, 102, 0.2)",
            hovertemplate="%{x}<br>%{y} new artists<extra></extra>",
        )
    )
    fig.update_layout(
        paper_bgcolor="#161b22",
        plot_bgcolor="#161b22",
        font=dict(color="#f0f6fc"),
        margin=dict(t=20, l=60, r=40, b=60),
        xaxis=dict(
            gridcolor="#30363d",
            color="#f0f6fc",
            title="Month",
            tickangle=-45,
        ),
        yaxis=dict(
            gridcolor="#30363d",
            color="#f0f6fc",
            title="New Artists Discovered",
            zeroline=False,
        ),
        hovermode="x unified",
    )
    return fig.to_dict()


@app.get("/charts", response_class=HTMLResponse)
async def charts_page(request: Request):
    """Charts page with the four artist charts."""
    return templates.TemplateResponse(request, "charts.html", {})


@app.get("/charts/discovery-years")
async def charts_discovery_years():
    """Scrobbles grouped by the year each artist was discovered."""
    with sqlite3.connect(DB_NAME) as conn:
        return charts.discovery_figure(conn).to_dict()


@app.get("/charts/diversity")
async def charts_diversity():
    """Top-5 share and variety score per month."""
    with sqlite3.connect(DB_NAME) as conn:
        return charts.diversity_figure(conn).to_dict()


@app.get("/charts/unlikely")
async def charts_unlikely():
    """Show the most statistically unlikely artist per month."""
    with sqlite3.connect(DB_NAME) as conn:
        return charts.unlikely_figure(conn).to_dict()


@app.get("/charts/race")
async def charts_race():
    """Show the animated race chart of the top artists per month."""
    with sqlite3.connect(DB_NAME) as conn:
        return charts.race_figure(conn).to_dict()


@app.get("/all-time", response_class=HTMLResponse)
async def all_time_page(request: Request):
    """All-time top charts page."""
    with sqlite3.connect(DB_NAME) as conn:
        stats = _get_dashboard_stats(conn)
    return templates.TemplateResponse(request, "alltime.html", {**stats})


# ---------------------------------------------------------------------------
# Chart.js data endpoints (simple JSON, no Plotly dependency)
# ---------------------------------------------------------------------------


@app.get("/data/timeline")
async def data_timeline(
    time_range: str = Query("all", alias="range", pattern="^(year|all)$"),
) -> dict:
    """Daily play counts and 7-day rolling average for Chart.js timeline.

    Parameters
    ----------
    time_range : str
        ``"all"`` for full history, ``"year"`` for last 365 days.

    Returns
    -------
    dict
        Keys: ``labels`` (date strings), ``plays`` (int list), ``rolling``
        (float list, 7-day centred rolling mean).
    """
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        if time_range == "all":
            cursor.execute("""
                SELECT DATE(timestamp, 'unixepoch') as date, COUNT(*) as plays
                FROM musiclibrary
                GROUP BY date ORDER BY date ASC
            """)
        else:
            cursor.execute("""
                SELECT DATE(timestamp, 'unixepoch') as date, COUNT(*) as plays
                FROM musiclibrary
                WHERE timestamp >= strftime('%s', 'now', '-365 days')
                GROUP BY date ORDER BY date ASC
            """)
        result = cursor.fetchall()

    if not result:
        return {"labels": [], "plays": [], "rolling": []}

    df = pd.DataFrame(result, columns=["date", "plays"])
    df["rolling7"] = df["plays"].rolling(7, center=True, min_periods=1).mean()
    return {
        "labels": df["date"].tolist(),
        "plays": df["plays"].tolist(),
        "rolling": df["rolling7"].round(1).tolist(),
    }


@app.get("/data/accumulated-listens")
async def data_accumulated_listens(
    item_type: str = "artists", limit: int = 10, align: bool = False
) -> dict:
    """Cumulative listen count data for top N items, for Chart.js.

    Parameters
    ----------
    item_type : str
        One of ``"artists"``, ``"albums"``, ``"songs"``.
    limit : int
        Number of top items to include.
    align : bool
        If True, each dataset x-axis starts at 0 (months since first play).

    Returns
    -------
    dict
        Keys: ``months`` (list or None), ``datasets`` (list of label+data),
        ``aligned`` (bool).
    """
    with sqlite3.connect(DB_NAME) as conn:
        if item_type == "artists":
            rows = conn.execute(
                """SELECT strftime('%Y-%m', m.timestamp, 'unixepoch') as month,
                          (SELECT m2.artist FROM musiclibrary m2
                           WHERE m2.artist_key = m.artist_key
                           GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) as label,
                          COUNT(*) as plays
                   FROM musiclibrary m
                   WHERE m.artist_key IN (
                       SELECT artist_key FROM musiclibrary
                       GROUP BY artist_key ORDER BY COUNT(*) DESC LIMIT ?
                   )
                   GROUP BY month, m.artist_key ORDER BY label, month""",
                (limit,),
            ).fetchall()
        elif item_type == "albums":
            rows = conn.execute(
                """SELECT strftime('%Y-%m', m.timestamp, 'unixepoch') as month,
                          (SELECT m2.artist FROM musiclibrary m2
                           WHERE m2.artist_key = m.artist_key
                           GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1)
                          || ' — ' ||
                          (SELECT m2.album FROM musiclibrary m2
                           WHERE m2.artist_key = m.artist_key AND m2.album_key = m.album_key
                           GROUP BY m2.album ORDER BY COUNT(*) DESC LIMIT 1) as label,
                          COUNT(*) as plays
                   FROM musiclibrary m
                   WHERE m.album_key != ''
                     AND (m.artist_key || '|||' || m.album_key) IN (
                         SELECT artist_key || '|||' || album_key FROM musiclibrary
                         WHERE album_key != ''
                         GROUP BY artist_key, album_key ORDER BY COUNT(*) DESC LIMIT ?
                     )
                   GROUP BY month, m.artist_key, m.album_key ORDER BY label, month""",
                (limit,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT strftime('%Y-%m', m.timestamp, 'unixepoch') as month,
                          (SELECT m2.artist FROM musiclibrary m2
                           WHERE m2.artist_key = m.artist_key
                           GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1)
                          || ' — ' ||
                          (SELECT m2.track FROM musiclibrary m2
                           WHERE m2.artist_key = m.artist_key AND m2.track_key = m.track_key
                           GROUP BY m2.track ORDER BY COUNT(*) DESC LIMIT 1) as label,
                          COUNT(*) as plays
                   FROM musiclibrary m
                   WHERE (m.artist_key || '|||' || m.track_key) IN (
                       SELECT artist_key || '|||' || track_key FROM musiclibrary
                       GROUP BY artist_key, track_key ORDER BY COUNT(*) DESC LIMIT ?
                   )
                   GROUP BY month, m.artist_key, m.track_key ORDER BY label, month""",
                (limit,),
            ).fetchall()

    if not rows:
        return {"months": [], "datasets": [], "aligned": align}

    df = pd.DataFrame(rows, columns=["month", "label", "plays"])
    pivot = df.pivot(index="month", columns="label", values="plays")
    pivot = pivot.reindex(sorted(pivot.index)).fillna(0)
    cumsum = pivot.cumsum()
    final_order = cumsum.iloc[-1].sort_values(ascending=False)
    cumsum = cumsum[final_order.index]

    if align:
        datasets = []
        for label in cumsum.columns:
            raw = pivot[label]
            first_pos = int((raw > 0).values.argmax()) if (raw > 0).any() else 0
            trimmed = cumsum[label].iloc[first_pos:]
            datasets.append(
                {
                    "label": label,
                    "data": [
                        {"x": i, "y": float(v)} for i, v in enumerate(trimmed.tolist())
                    ],
                }
            )
        return {"months": None, "datasets": datasets, "aligned": True}

    return {
        "months": cumsum.index.tolist(),
        "datasets": [
            {"label": col, "data": [float(v) for v in cumsum[col].tolist()]}
            for col in cumsum.columns
        ],
        "aligned": False,
    }


@app.get("/data/time-spent")
async def data_time_spent_chartjs(item_type: str = "artists", limit: int = 50) -> dict:
    """Total listening time data for top N items, for Chart.js horizontal bar.

    Parameters
    ----------
    item_type : str
        One of ``"artists"``, ``"albums"``, ``"songs"``.
    limit : int
        Number of items to return.

    Returns
    -------
    dict
        Keys: ``labels`` (reversed, bottom-to-top), ``values`` (hours),
        ``hover`` (formatted strings).
    """
    with sqlite3.connect(DB_NAME) as conn:
        if item_type == "artists":
            rows = conn.execute(
                """SELECT (SELECT m2.artist FROM musiclibrary m2
                           WHERE m2.artist_key = m.artist_key
                           GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1) as label,
                          SUM(td.duration_ms) as total_ms
                   FROM musiclibrary m
                   JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
                   WHERE td.duration_ms IS NOT NULL
                   GROUP BY m.artist_key ORDER BY total_ms DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        elif item_type == "albums":
            rows = conn.execute(
                """SELECT (SELECT m2.artist FROM musiclibrary m2
                           WHERE m2.artist_key = m.artist_key
                           GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1)
                          || ' — ' ||
                          (SELECT m2.album FROM musiclibrary m2
                           WHERE m2.artist_key = m.artist_key AND m2.album_key = m.album_key
                           GROUP BY m2.album ORDER BY COUNT(*) DESC LIMIT 1) as label,
                          SUM(td.duration_ms) as total_ms
                   FROM musiclibrary m
                   JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
                   WHERE td.duration_ms IS NOT NULL AND m.album_key != ''
                   GROUP BY m.artist_key, m.album_key ORDER BY total_ms DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT (SELECT m2.artist FROM musiclibrary m2
                           WHERE m2.artist_key = m.artist_key
                           GROUP BY m2.artist ORDER BY COUNT(*) DESC LIMIT 1)
                          || ' — ' ||
                          (SELECT m2.track FROM musiclibrary m2
                           WHERE m2.artist_key = m.artist_key AND m2.track_key = m.track_key
                           GROUP BY m2.track ORDER BY COUNT(*) DESC LIMIT 1) as label,
                          SUM(td.duration_ms) as total_ms
                   FROM musiclibrary m
                   JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
                   WHERE td.duration_ms IS NOT NULL
                   GROUP BY m.artist_key, m.track_key ORDER BY total_ms DESC LIMIT ?""",
                (limit,),
            ).fetchall()

    if not rows:
        return {"labels": [], "values": [], "hover": []}

    labels = [row[0] for row in rows]
    ms_vals = [row[1] for row in rows]
    hours = [round(ms / 3_600_000, 2) for ms in ms_vals]
    hover = [
        f"{int(ms // 3_600_000)}h {int((ms % 3_600_000) // 60_000)}m" for ms in ms_vals
    ]
    return {"labels": labels, "values": hours, "hover": hover}


@app.get("/charts/accumulated-listens")
async def accumulated_listens_chart(
    item_type: str = "artists", limit: int = 50, align: bool = False
) -> dict:
    """Cumulative listen count over time for top N artists/albums/songs.

    Parameters
    ----------
    item_type : str
        One of "artists", "albums", or "songs".
    limit : int
        Number of top items to include.
    align : bool
        If True, each trace x-axis starts at 0 (months since first play)
        instead of the absolute calendar month.

    Returns
    -------
    dict
        Plotly figure dict.
    """
    with sqlite3.connect(DB_NAME) as conn:
        if item_type == "artists":
            rows = conn.execute(
                """SELECT strftime('%Y-%m', m.timestamp, 'unixepoch') as month,
                          m.artist as label,
                          COUNT(*) as plays
                   FROM musiclibrary m
                   WHERE m.artist IN (
                       SELECT artist FROM musiclibrary
                       GROUP BY artist ORDER BY COUNT(*) DESC LIMIT ?
                   )
                   GROUP BY month, m.artist
                   ORDER BY m.artist, month""",
                (limit,),
            ).fetchall()
        elif item_type == "albums":
            rows = conn.execute(
                """SELECT strftime('%Y-%m', m.timestamp, 'unixepoch') as month,
                          m.artist || ' — ' || m.album as label,
                          COUNT(*) as plays
                   FROM musiclibrary m
                   WHERE m.album != ''
                     AND (m.artist || '|||' || m.album) IN (
                         SELECT artist || '|||' || album FROM musiclibrary
                         WHERE album != ''
                         GROUP BY artist, album ORDER BY COUNT(*) DESC LIMIT ?
                     )
                   GROUP BY month, label
                   ORDER BY label, month""",
                (limit,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT strftime('%Y-%m', m.timestamp, 'unixepoch') as month,
                          m.artist || ' — ' || m.track as label,
                          COUNT(*) as plays
                   FROM musiclibrary m
                   WHERE (m.artist || '|||' || m.track) IN (
                       SELECT artist || '|||' || track FROM musiclibrary
                       GROUP BY artist, track ORDER BY COUNT(*) DESC LIMIT ?
                   )
                   GROUP BY month, label
                   ORDER BY label, month""",
                (limit,),
            ).fetchall()

    if not rows:
        return go.Figure().to_dict()

    df = pd.DataFrame(rows, columns=["month", "label", "plays"])
    pivot = df.pivot(index="month", columns="label", values="plays")
    pivot = pivot.reindex(sorted(pivot.index)).fillna(0)
    cumsum = pivot.cumsum()

    final_order = cumsum.iloc[-1].sort_values(ascending=False)
    cumsum = cumsum[final_order.index]

    top_visible = 10
    fig = go.Figure()
    x_title = "Months since first listen" if align else "Month"
    for i, label in enumerate(cumsum.columns):
        visible: bool | str = True if i < top_visible else "legendonly"
        if align:
            raw = pivot[label]
            first_idx = raw[raw > 0].index[0] if (raw > 0).any() else raw.index[0]
            trimmed = cumsum[label][cumsum.index >= first_idx]
            x_vals: list = list(range(len(trimmed)))
            y_vals = trimmed.tolist()
        else:
            x_vals = cumsum.index.tolist()
            y_vals = cumsum[label].tolist()
        fig.add_trace(
            go.Scatter(
                x=x_vals,
                y=y_vals,
                name=label,
                mode="lines",
                visible=visible,
                line=dict(width=2),
                hovertemplate=f"{label}<br>%{{y:,}} plays<extra></extra>",
            )
        )

    fig.update_layout(
        paper_bgcolor="#161b22",
        plot_bgcolor="#161b22",
        font=dict(color="#f0f6fc"),
        legend=dict(bgcolor="#0d1117", bordercolor="#30363d", borderwidth=1),
        hovermode="closest",
        margin=dict(t=10, r=20),
        xaxis=dict(gridcolor="#30363d", color="#f0f6fc", title=x_title),
        yaxis=dict(gridcolor="#30363d", color="#f0f6fc", title="Cumulative plays"),
    )
    return fig.to_dict()


@app.get("/charts/time-spent")
async def time_spent_chart(item_type: str = "artists", limit: int = 50):
    """Total time spent on top N artists/albums/songs as a horizontal bar chart."""
    with sqlite3.connect(DB_NAME) as conn:
        if item_type == "artists":
            rows = conn.execute(
                """SELECT m.artist as label, SUM(td.duration_ms) as total_ms
                   FROM musiclibrary m
                   JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
                   WHERE td.duration_ms IS NOT NULL
                   GROUP BY m.artist
                   ORDER BY total_ms DESC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
        elif item_type == "albums":
            rows = conn.execute(
                """SELECT m.artist || ' — ' || m.album as label,
                          SUM(td.duration_ms) as total_ms
                   FROM musiclibrary m
                   JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
                   WHERE td.duration_ms IS NOT NULL AND m.album != ''
                   GROUP BY m.artist, m.album
                   ORDER BY total_ms DESC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT m.artist || ' — ' || m.track as label,
                          SUM(td.duration_ms) as total_ms
                   FROM musiclibrary m
                   JOIN track_durations td ON td.artist = m.artist AND td.track = m.track
                   WHERE td.duration_ms IS NOT NULL
                   GROUP BY m.artist, m.track
                   ORDER BY total_ms DESC
                   LIMIT ?""",
                (limit,),
            ).fetchall()

    if not rows:
        return go.Figure().to_dict()

    labels = [row[0] for row in rows][::-1]
    ms_vals = [row[1] for row in rows][::-1]
    hours = [ms / 3_600_000 for ms in ms_vals]
    hover = [
        f"{int(ms // 3_600_000)}h {int((ms % 3_600_000) // 60_000)}m" for ms in ms_vals
    ]

    fig = go.Figure(
        go.Bar(
            x=hours,
            y=labels,
            orientation="h",
            marker_color="#1f6feb",
            marker_opacity=0.8,
            customdata=hover,
            hovertemplate="%{y}<br>%{customdata}<extra></extra>",
        )
    )
    fig.update_layout(
        paper_bgcolor="#161b22",
        plot_bgcolor="#161b22",
        font=dict(color="#f0f6fc"),
        height=max(400, len(labels) * 22 + 80),
        margin=dict(t=10, r=20, b=40),
        xaxis=dict(gridcolor="#30363d", color="#f0f6fc", title="Hours"),
        yaxis=dict(gridcolor="#30363d", color="#f0f6fc", automargin=True),
    )
    return fig.to_dict()


def main():
    """Run the application server."""
    uvicorn.run(app, host="0.0.0.0", port=8000)


if __name__ == "__main__":
    main()
