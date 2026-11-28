"""Tests for fetching artist tags (genres) from MusicBrainz."""

import json
import sqlite3
import threading
import time as _time

import requests

from lytter.app import fetch_and_cache_artist_genres

SEARCH_RESULT = {"artists": [{"id": "mbid-123", "name": "Radiohead"}]}
ERROR_STATUS = 400
EXPECTED_SEARCH_CALLS = 3
EXPECTED_THREADS = 2
EXPECTED_PACE_SECONDS = 1.1
ARTIST_TAGS = {
    "tags": [
        {"count": 5, "name": "math rock"},
        {"count": 123, "name": "rock"},
    ]
}


def _create_genres_table(db):
    with sqlite3.connect(db) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS artist_genres (
                artist TEXT PRIMARY KEY,
                tags TEXT NOT NULL,
                fetched_at INTEGER NOT NULL
            )
        """)


def _read_tags(db, artist):
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT tags FROM artist_genres WHERE artist = ?", (artist,)
        ).fetchone()
    return json.loads(row[0]) if row else None


def test_tags_mapped_with_counts(test_db, monkeypatch):
    """MB tags map to the stored format with count as weight, count-desc."""
    _create_genres_table(test_db)
    sleeps: list[float] = []

    current_url = ""

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            if "inc=tags" in current_url:
                return ARTIST_TAGS
            return SEARCH_RESULT

    def fake_get(url, *args, **kwargs):
        nonlocal current_url
        current_url = url
        return FakeResponse()

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr("lytter.app._time.sleep", sleeps.append)

    fetch_and_cache_artist_genres("Radiohead")

    tags = _read_tags(test_db, "Radiohead")
    assert tags == [
        {"tag": "rock", "weight": 123},
        {"tag": "math rock", "weight": 5},
    ]


def test_empty_result_cached(test_db, monkeypatch):
    """An artist with no MB match caches an empty tag list."""
    _create_genres_table(test_db)
    sleeps: list[float] = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"artists": []}

    monkeypatch.setattr(requests, "get", FakeResponse())
    monkeypatch.setattr("lytter.app._time.sleep", sleeps.append)

    fetch_and_cache_artist_genres("No Such Artist")

    assert _read_tags(test_db, "No Such Artist") == []


def test_fetch_paces_requests(test_db, monkeypatch):
    """Every MusicBrainz call sits behind a 1.1 s sleep."""
    _create_genres_table(test_db)
    sleeps: list[float] = []

    current_url = ""

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            if "inc=tags" in current_url:
                return ARTIST_TAGS
            return SEARCH_RESULT

    def fake_get(url, *args, **kwargs):
        nonlocal current_url
        current_url = url
        return FakeResponse()

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr("lytter.app._time.sleep", sleeps.append)

    fetch_and_cache_artist_genres("Radiohead")

    assert sleeps == [1.1, 1.1]


def test_search_retries_on_503(test_db, monkeypatch):
    """A 503 from MusicBrainz retries with backoff, and the match still lands."""
    _create_genres_table(test_db)
    sleeps: list[float] = []
    calls: list[str] = []

    class FakeResponse:
        def __init__(self, status):
            self.status_code = status

        def raise_for_status(self):
            if self.status_code >= ERROR_STATUS:
                raise requests.HTTPError(f"{self.status_code}", response=self)  # type: ignore[arg-type]

        def json(self):
            return SEARCH_RESULT

    def fake_get(url, *args, **kwargs):
        calls.append(url)
        # First search call 503s, the retry succeeds
        if len(calls) == 1:
            return FakeResponse(503)
        return FakeResponse(200)

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr("lytter.app._time.sleep", sleeps.append)

    fetch_and_cache_artist_genres("Radiohead")

    assert len(calls) == EXPECTED_SEARCH_CALLS  # search + retry + tags detail
    assert sleeps == [1.1, 1.1, 1.1, 1.1]  # backoff, rate limit, rate limit, detail


def test_search_no_retry_on_4xx(test_db, monkeypatch):
    """A 4xx error gives up without a retry storm."""
    _create_genres_table(test_db)
    sleeps: list[float] = []
    calls: list[str] = []

    class FakeResponse:
        status_code = 400

        def raise_for_status(self):
            raise requests.HTTPError("400")

        def json(self):
            return {}

    def fake_get(url, *args, **kwargs):
        calls.append(url)
        return FakeResponse()

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr("lytter.app._time.sleep", sleeps.append)

    fetch_and_cache_artist_genres("Bad Artist")

    assert len(calls) == 1
    assert _read_tags(test_db, "Bad Artist") == []


def test_search_paces_concurrent_calls(test_db, monkeypatch):
    """Two threads searching at once stay 1.1 s apart, not 503 each other."""
    _create_genres_table(test_db)
    stamps: list[float] = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return SEARCH_RESULT

    def fake_get(url, *args, **kwargs):
        if "query=artist:" in url:
            stamps.append(_time.time())
        return FakeResponse()

    monkeypatch.setattr(requests, "get", fake_get)
    # No sleep monkeypatch: the pacing must come from the real sleep
    threads = [
        threading.Thread(target=fetch_and_cache_artist_genres, args=("Radiohead",))
        for _ in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(stamps) == EXPECTED_THREADS
    assert stamps[1] - stamps[0] >= EXPECTED_PACE_SECONDS
