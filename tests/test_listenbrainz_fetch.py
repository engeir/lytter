"""Tests for the ListenBrainz scrobble fetcher."""

import sqlite3
import time

import requests

import lytter.app as app_module
from lytter.app import CONSECUTIVE_SCROBBLES_THRESHOLD, GetScrobbles, parse_lb_listens

SAMPLE_PAYLOAD = {
    "payload": {
        "count": 2,
        "listens": [
            {
                "listened_at": 1700000000,
                "track_metadata": {
                    "artist_name": "Radiohead",
                    "release_name": "In Rainbows",
                    "track_name": "Weird Fishes",
                    "additional_info": {
                        "artist_mbids": ["a74b1b7f-71a5-11e3-a1bd-080027017d34"],
                        "release_mbid": "release-mbid-1",
                        "recording_mbid": "recording-mbid-1",
                    },
                },
            },
            {
                "listened_at": 1699999000,
                "track_metadata": {
                    "artist_name": "Radiohead",
                    "release_name": "OK Computer",
                    "track_name": "Karma Police",
                },
            },
        ],
        "paging_url": "https://api.listenbrainz.org/1/user/testuser/listens?max_ts=1699999000",
    }
}

SAMPLE_TS = 1_700_000_000
EXPECTED_NEW_LISTENS = 2
RETRY_BACKOFF_SECONDS = 5

PAYLOAD_MISSING_RELEASE = {
    "payload": {
        "count": 1,
        "listens": [
            {
                "listened_at": 1700000001,
                "track_metadata": {
                    "artist_name": "Some Artist",
                    "track_name": "No Album Song",
                },
            }
        ],
    }
}


def test_parse_listen_fields():
    """A full listen maps to artist, album, track, timestamp, and MBIDs."""
    listens = parse_lb_listens(SAMPLE_PAYLOAD)
    assert listens[0]["artist"] == "Radiohead"
    assert listens[0]["track"] == "Weird Fishes"
    assert listens[0]["album"] == "In Rainbows"
    assert listens[0]["timestamp"] == SAMPLE_TS
    assert listens[0]["artist_mbid"] == "a74b1b7f-71a5-11e3-a1bd-080027017d34"
    assert listens[0]["album_mbid"] == "release-mbid-1"
    assert listens[0]["track_mbid"] == "recording-mbid-1"
    assert listens[1]["artist"] == "Radiohead"
    assert listens[1]["track"] == "Karma Police"


def test_listen_missing_fields():
    """A listen without release data maps to an empty album and NULL MBIDs."""
    listens = parse_lb_listens(PAYLOAD_MISSING_RELEASE)
    assert listens[0]["album"] == ""
    assert listens[0]["album_mbid"] is None
    assert listens[0]["track_mbid"] is None


def test_incremental_stops_at_threshold(test_db, monkeypatch):
    """51 existing listens in a row must stop the incremental update."""
    monkeypatch.setenv("LISTENBRAINZ_USER_NAME", "testuser")

    now = int(time.time())
    seed_rows = [
        ("Radiohead", "OK Computer", f"Track {i}", now - i)
        for i in range(CONSECUTIVE_SCROBBLES_THRESHOLD + 1)
    ]
    listens = [
        {
            "listened_at": ts,
            "track_metadata": {
                "artist_name": artist,
                "release_name": album,
                "track_name": track,
            },
        }
        for artist, album, track, ts in seed_rows
    ]
    with sqlite3.connect(test_db) as conn:
        conn.executemany(
            "INSERT INTO musiclibrary "
            "(artist, album, track, timestamp, artist_key, album_key, track_key) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                (
                    artist,
                    album,
                    track,
                    ts,
                    app_module.normalize_name(artist, "artist"),
                    app_module.normalize_name(album, "album"),
                    app_module.normalize_name(track, "track"),
                )
                for artist, album, track, ts in seed_rows
            ],
        )
    payload = {"payload": {"count": len(listens), "listens": listens}}

    calls: list[str] = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return payload

    def fake_get(url: str, *args, **kwargs):
        calls.append(url)
        return FakeResponse()

    monkeypatch.setattr(requests, "get", fake_get)

    count = GetScrobbles().get_scrobbles()
    assert count == 0
    # Stop must come from the threshold, not from running out of pages.
    assert len(calls) == 1


def test_full_walks_pages_by_max_ts(test_db, monkeypatch):
    """A full update must follow pages by max_ts when paging_url is absent."""
    monkeypatch.setenv("LISTENBRAINZ_USER_NAME", "testuser")

    now = int(time.time())
    page_one = [
        {
            "listened_at": now,
            "track_metadata": {
                "artist_name": "Radiohead",
                "release_name": "OK Computer",
                "track_name": "New Song",
            },
        },
        {
            "listened_at": now - 10,
            "track_metadata": {
                "artist_name": "Radiohead",
                "release_name": "OK Computer",
                "track_name": "Existing Song",
            },
        },
    ]
    page_two = [
        {
            "listened_at": 1600000000,
            "track_metadata": {
                "artist_name": "Radiohead",
                "release_name": "OK Computer",
                "track_name": "Old Song",
            },
        }
    ]
    with sqlite3.connect(test_db) as conn:
        conn.execute(
            "INSERT INTO musiclibrary "
            "(artist, album, track, timestamp, artist_key, album_key, track_key) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                "Radiohead",
                "OK Computer",
                "Existing Song",
                now - 10,
                app_module.normalize_name("Radiohead", "artist"),
                app_module.normalize_name("OK Computer", "album"),
                app_module.normalize_name("Existing Song", "track"),
            ),
        )

    urls: list[str] = []

    class FakeResponse:
        def __init__(self, listens):
            self.listens = listens

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "payload": {
                    "count": len(self.listens),
                    "listens": self.listens,
                    "oldest_listen_ts": min(
                        (li["listened_at"] for li in self.listens), default=0
                    ),
                }
            }

    def fake_get(url, *args, **kwargs):
        urls.append(url)
        if "max_ts=1599999999" in url:
            return FakeResponse([])
        if "max_ts" in url:
            return FakeResponse(page_two)
        return FakeResponse(page_one)

    monkeypatch.setattr(requests, "get", fake_get)

    count = GetScrobbles().get_scrobbles(full=True)

    EXPECTED_NEW_LISTENS = 2
    EXPECTED_PAGE_CALLS = 3
    assert count == EXPECTED_NEW_LISTENS
    assert len(urls) == EXPECTED_PAGE_CALLS
    assert "max_ts" in urls[1]


def test_full_retries_a_failed_page(test_db, monkeypatch):
    """A transient fetch failure must not end the full walk."""
    monkeypatch.setenv("LISTENBRAINZ_USER_NAME", "testuser")

    now = int(time.time())
    page_one = [
        {
            "listened_at": now,
            "track_metadata": {
                "artist_name": "Radiohead",
                "release_name": "OK Computer",
                "track_name": "New Song",
            },
        }
    ]
    page_two = [
        {
            "listened_at": 1600000000,
            "track_metadata": {
                "artist_name": "Radiohead",
                "release_name": "OK Computer",
                "track_name": "Old Song",
            },
        }
    ]
    sleeps: list[float] = []
    calls: list[str] = []

    class FakeResponse:
        def __init__(self, listens):
            self.listens = listens

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "payload": {
                    "count": len(self.listens),
                    "listens": self.listens,
                    "oldest_listen_ts": min(
                        (li["listened_at"] for li in self.listens), default=0
                    ),
                }
            }

    def fake_get(url, *args, **kwargs):
        calls.append(url)
        if "max_ts=1599999999" in url:
            return FakeResponse([])
        if "max_ts" in url:
            # First attempt fails, the retry must succeed
            if calls.count(url) == 1:
                raise RuntimeError("transient failure")
            return FakeResponse(page_two)
        return FakeResponse(page_one)

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr("lytter.app._time.sleep", sleeps.append)

    count = GetScrobbles().get_scrobbles(full=True)

    assert count == EXPECTED_NEW_LISTENS
    assert any(s >= RETRY_BACKOFF_SECONDS for s in sleeps)


def test_new_listens_are_inserted(test_db, monkeypatch):
    """A fresh listen absent from the DB must be inserted and counted."""
    monkeypatch.setenv("LISTENBRAINZ_USER_NAME", "testuser")

    listens = [
        {
            "listened_at": 1700000000,
            "track_metadata": {
                "artist_name": "Radiohead",
                "release_name": "In Rainbows",
                "track_name": "Weird Fishes",
                "additional_info": {
                    "artist_mbids": ["a74b1b7f-71a5-11e3-a1bd-080027017d34"],
                },
            },
        }
    ]
    payload = {"payload": {"count": 1, "listens": listens}}
    calls: list[str] = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return payload

    def fake_get(url: str, *args, **kwargs):
        calls.append(url)
        return FakeResponse()

    monkeypatch.setattr(requests, "get", fake_get)

    count = GetScrobbles().get_scrobbles()
    assert count == 1
    with sqlite3.connect(test_db) as conn:
        row = conn.execute(
            "SELECT artist, track, artist_mbid FROM musiclibrary WHERE timestamp = 1700000000"
        ).fetchone()
    assert row[0] == "Radiohead"
    assert row[1] == "Weird Fishes"
    assert row[2] == "a74b1b7f-71a5-11e3-a1bd-080027017d34"
