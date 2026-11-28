"""Tests for fetching track metadata with ListenBrainz global stats."""

import sqlite3

import requests

from lytter.app import fetch_and_cache_track_metadata

MB_SEARCH_RESULT = {"artists": [{"id": "mbid-123", "name": "Radiohead"}]}
SPOTIFY_RESULT = {
    "tracks": {
        "items": [
            {
                "popularity": 70,
                "album": {
                    "release_date": "2007-12-28",
                    "images": [{"url": "https://example.com/art.jpg"}],
                },
            }
        ]
    }
}
EXPECTED_POPULARITY = 70
EXPECTED_LISTENERS = 12345
EXPECTED_PLAYS = 98765

LB_STATS = {
    "payload": {
        "artist_mbid": "mbid-123",
        "artist_name": "Radiohead",
        "total_user_count": EXPECTED_LISTENERS,
        "total_listen_count": EXPECTED_PLAYS,
    }
}


def _create_metadata_table(db):
    with sqlite3.connect(db) as conn:
        conn.execute("""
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


def _read_row(db, artist, track):
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM track_metadata WHERE artist = ? AND track = ?",
            (artist, track),
        ).fetchone()
    return dict(row) if row else None


def test_global_stats_from_listenbrainz(test_db, monkeypatch):
    """Spotify fills art and popularity, ListenBrainz fills the global counts."""
    _create_metadata_table(test_db)
    monkeypatch.setattr("lytter.app._spotify_get_token", lambda: "fake-token")
    current_url = ""

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            if "stats/artist" in current_url:
                return LB_STATS
            if "api.spotify.com" in current_url:
                return SPOTIFY_RESULT
            return MB_SEARCH_RESULT

    def fake_get(url, *args, **kwargs):
        nonlocal current_url
        current_url = url
        return FakeResponse()

    monkeypatch.setattr(requests, "get", fake_get)

    fetch_and_cache_track_metadata("Radiohead", "Weird Fishes")

    row = _read_row(test_db, "Radiohead", "Weird Fishes")
    assert row["popularity"] == EXPECTED_POPULARITY
    assert row["album_art_url"] == "https://example.com/art.jpg"
    assert row["global_listeners"] == EXPECTED_LISTENERS
    assert row["global_plays"] == EXPECTED_PLAYS


def test_global_stats_null_on_failure(test_db, monkeypatch):
    """A failing stats call leaves the global counts NULL, the row still lands."""
    _create_metadata_table(test_db)
    monkeypatch.setattr("lytter.app._spotify_get_token", lambda: "fake-token")
    current_url = ""

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            if "stats/artist" in current_url:
                raise RuntimeError("stats unavailable")
            if "api.spotify.com" in current_url:
                return SPOTIFY_RESULT
            return MB_SEARCH_RESULT

    def fake_get(url, *args, **kwargs):
        nonlocal current_url
        current_url = url
        return FakeResponse()

    monkeypatch.setattr(requests, "get", fake_get)

    fetch_and_cache_track_metadata("Radiohead", "Weird Fishes")

    row = _read_row(test_db, "Radiohead", "Weird Fishes")
    assert row["popularity"] == EXPECTED_POPULARITY
    assert row["global_listeners"] is None
    assert row["global_plays"] is None
