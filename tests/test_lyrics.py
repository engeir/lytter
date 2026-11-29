"""Tests for the lyrics lookup and cache."""

import sqlite3
import types

import requests

import lytter.app as app_module


def _read_lyrics_row():
    """Return the single lyrics row as (lyrics, fetched_at)."""
    with sqlite3.connect(app_module.DB_NAME) as conn:
        return conn.execute("SELECT lyrics, fetched_at FROM lyrics").fetchone()


def _read_lyrics_count():
    """Return the number of lyrics rows."""
    with sqlite3.connect(app_module.DB_NAME) as conn:
        return conn.execute("SELECT COUNT(*) FROM lyrics").fetchone()[0]


class _FakeResponse:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        """Return the canned payload."""
        return self._payload


def test_lrclib_lyrics_need_no_genius_token(test_db, monkeypatch):
    """LRCLIB returns lyrics without a Genius token."""
    monkeypatch.delenv("GENIUS_TOKEN", raising=False)
    calls: list[tuple] = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return _FakeResponse([{"plainLyrics": "First line\nSecond line"}])

    monkeypatch.setattr(requests, "get", fake_get)
    app_module.fetch_and_cache_lyrics("Radiohead", "Creep")

    assert calls[0][0] == app_module.LRCLIB_SEARCH_URL
    assert calls[0][1]["params"] == {
        "artist_name": "Radiohead",
        "track_name": "Creep",
    }
    assert _read_lyrics_row()[0] == "First line\nSecond line"


def test_blank_lrclib_lyrics_cache_an_empty_result(test_db, monkeypatch):
    """Blank plain lyrics count as empty and cache a NULL row."""
    monkeypatch.delenv("GENIUS_TOKEN", raising=False)
    monkeypatch.setattr(
        requests,
        "get",
        lambda *args, **kwargs: _FakeResponse(
            [{"plainLyrics": ""}, {"plainLyrics": None}]
        ),
    )
    app_module.fetch_and_cache_lyrics("Radiohead", "Creep")

    row = _read_lyrics_row()
    assert row is not None
    assert row[0] is None


def test_failed_lrclib_lookup_caches_an_empty_result(test_db, monkeypatch):
    """A failed LRCLIB request still writes a cache row."""
    monkeypatch.delenv("GENIUS_TOKEN", raising=False)

    def fake_get(*args, **kwargs):
        raise requests.RequestException("boom")

    monkeypatch.setattr(requests, "get", fake_get)
    app_module.fetch_and_cache_lyrics("Radiohead", "Creep")

    row = _read_lyrics_row()
    assert row is not None
    assert row[0] is None


def test_genius_runs_when_lrclib_fails(test_db, monkeypatch):
    """Genius supplies lyrics when LRCLIB returns nothing."""
    monkeypatch.setenv("GENIUS_TOKEN", "fake-token")
    calls: list[tuple] = []

    def fake_get(*args, **kwargs):
        calls.append(args)
        raise requests.RequestException("boom")

    class _FakeSong:
        lyrics = "Genius lyrics\n1 Embed"

    class _FakeGenius:
        def __init__(self, *args, **kwargs):
            pass

        def search_song(self, track, artist):
            return _FakeSong()

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(
        app_module, "_lyricsgenius", types.SimpleNamespace(Genius=_FakeGenius)
    )
    app_module.fetch_and_cache_lyrics("Radiohead", "Creep")

    assert calls
    assert _read_lyrics_row()[0] == "Genius lyrics"


def test_song_hides_lyrics_after_an_empty_lookup(client, monkeypatch):
    """A cached empty result removes the lyrics card on the next view."""
    monkeypatch.delenv("GENIUS_TOKEN", raising=False)
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: _FakeResponse([]))

    def fake_bg(fn, *args):
        if fn is app_module.fetch_and_cache_lyrics:
            fn(*args)

    monkeypatch.setattr(app_module, "_bg", fake_bg)

    client.get("/song/Radiohead/Paranoid%20Android")
    second = client.get("/song/Radiohead/Paranoid%20Android")

    assert ">Lyrics</h5>" not in second.text
    assert _read_lyrics_count() == 1
    assert _read_lyrics_row()[0] is None
