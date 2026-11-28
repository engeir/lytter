"""Tests for fetching artist tags (genres) from MusicBrainz."""

import json
import sqlite3

import requests

from lytter.app import fetch_and_cache_artist_genres

SEARCH_RESULT = {"artists": [{"id": "mbid-123", "name": "Radiohead"}]}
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
