"""Tests for fetching similar artists from the ListenBrainz Labs API."""

import json
import sqlite3

import requests

from lytter.app import fetch_and_cache_artist_metadata

MB_SEARCH_RESULT = {"artists": [{"id": "mbid-123", "name": "Radiohead"}]}
LABS_SIMILAR = [
    {
        "artist_mbid": "5b11f4ce-a62d-471e-81fc-a69a8278c7da",
        "name": "Nirvana",
        "score": 3665,
        "reference_mbid": "mbid-123",
    },
    {
        "artist_mbid": "8bfac288-ccc5-448d-9573-c33ea2aa5c30",
        "name": "Red Hot Chili Peppers",
        "score": 3326,
        "reference_mbid": "mbid-123",
    },
]


def _create_metadata_table(db):
    with sqlite3.connect(db) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS artist_metadata (
                artist TEXT PRIMARY KEY,
                bio TEXT,
                similar_artists TEXT,
                fetched_at INTEGER NOT NULL
            )
        """)


def _read_similar(db, artist):
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT similar_artists FROM artist_metadata WHERE artist = ?", (artist,)
        ).fetchone()
    return json.loads(row[0]) if row else None


class _NoLastfmNetwork:
    """Stand-in for the Last.fm network so tests make no real HTTP calls."""

    def get_artist(self, name):
        raise RuntimeError("no network in tests")


def test_similar_mapped(test_db, monkeypatch):
    """Labs items map to artist + match, with the 0-10000 score scaled down."""
    _create_metadata_table(test_db)
    monkeypatch.setattr("lytter.app.network", _NoLastfmNetwork())
    current_url = ""

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            if "labs.api.listenbrainz.org" in current_url:
                return LABS_SIMILAR
            return MB_SEARCH_RESULT

    def fake_get(url, *args, **kwargs):
        nonlocal current_url
        current_url = url
        return FakeResponse()

    monkeypatch.setattr(requests, "get", fake_get)

    fetch_and_cache_artist_metadata("Radiohead")

    assert _read_similar(test_db, "Radiohead") == [
        {"artist": "Nirvana", "match": 0.37},
        {"artist": "Red Hot Chili Peppers", "match": 0.33},
    ]


def test_similar_empty_cached(test_db, monkeypatch):
    """An artist with no MB match caches an empty similar list."""
    _create_metadata_table(test_db)
    monkeypatch.setattr("lytter.app.network", _NoLastfmNetwork())

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"artists": []}

    monkeypatch.setattr(requests, "get", FakeResponse())

    fetch_and_cache_artist_metadata("No Such Artist")

    assert _read_similar(test_db, "No Such Artist") == []
