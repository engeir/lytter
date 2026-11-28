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
                "track_name": "Weird Fishes",
                "artist_name": "Radiohead",
                "release_name": "In Rainbows",
                "artist_mbids": ["a74b1b7f-71a5-11e3-a1bd-080027017d34"],
                "release_mbid": "release-mbid-1",
                "mbids": ["recording-mbid-1"],
            },
            {
                "listened_at": 1699999000,
                "track_name": "Karma Police",
                "artist_name": "Radiohead",
                "release_name": "OK Computer",
            },
        ],
        "paging_url": "https://api.listenbrainz.org/1/user/testuser/listens?max_ts=1699999000",
    }
}

SAMPLE_TS = 1_700_000_000

PAYLOAD_MISSING_RELEASE = {
    "payload": {
        "count": 1,
        "listens": [
            {
                "listened_at": 1700000001,
                "track_name": "No Album Song",
                "artist_name": "Some Artist",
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

    listens = [
        {
            "listened_at": int(time.time()) - i,
            "track_name": f"Track {i}",
            "artist_name": "Radiohead",
            "release_name": "OK Computer",
        }
        for i in range(CONSECUTIVE_SCROBBLES_THRESHOLD + 1)
    ]
    with sqlite3.connect(test_db) as conn:
        conn.executemany(
            "INSERT INTO musiclibrary "
            "(artist, album, track, timestamp, artist_key, album_key, track_key) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                (
                    ln["artist_name"],
                    ln["release_name"],
                    ln["track_name"],
                    ln["listened_at"],
                    app_module.normalize_name(str(ln["artist_name"]), "artist"),
                    app_module.normalize_name(str(ln["release_name"]), "album"),
                    app_module.normalize_name(str(ln["track_name"]), "track"),
                )
                for ln in listens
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


def test_new_listens_are_inserted(test_db, monkeypatch):
    """A fresh listen absent from the DB must be inserted and counted."""
    monkeypatch.setenv("LISTENBRAINZ_USER_NAME", "testuser")

    listens = [
        {
            "listened_at": 1700000000,
            "track_name": "Weird Fishes",
            "artist_name": "Radiohead",
            "release_name": "In Rainbows",
            "artist_mbids": ["a74b1b7f-71a5-11e3-a1bd-080027017d34"],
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
