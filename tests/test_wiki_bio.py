"""Tests for fetching the artist bio from Wikipedia via MusicBrainz relations."""

import sqlite3

import requests

from lytter.app import fetch_and_cache_artist_metadata

MB_SEARCH_RESULT = {"artists": [{"id": "mbid-123", "name": "Radiohead"}]}
URL_RELS = {
    "relations": [
        {
            "type": "wikipedia",
            "url": {"resource": "https://en.wikipedia.org/wiki/Radiohead"},
        }
    ]
}
WIKI_SUMMARY = {"extract": "Radiohead are an English rock band, formed in 1985."}
WIKIDATA_ENTITY = {
    "entities": {
        "Q1064925": {
            "sitelinks": {"enwiki": {"title": "Radiohead"}},
        }
    }
}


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


def _read_bio(db, artist):
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT bio FROM artist_metadata WHERE artist = ?", (artist,)
        ).fetchone()
    return row[0] if row else None


def test_bio_from_wikipedia(test_db, monkeypatch):
    """The en.wikipedia relation gives a summary, and the extract lands in bio."""
    _create_metadata_table(test_db)
    current_url = ""

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            if "en.wikipedia.org/api/rest_v1" in current_url:
                return WIKI_SUMMARY
            if "inc=url-rels" in current_url:
                return URL_RELS
            return MB_SEARCH_RESULT

    def fake_get(url, *args, **kwargs):
        nonlocal current_url
        current_url = url
        return FakeResponse()

    monkeypatch.setattr(requests, "get", fake_get)

    fetch_and_cache_artist_metadata("Radiohead")

    assert _read_bio(test_db, "Radiohead").startswith("Radiohead are")


def test_bio_falls_back_to_wikidata(test_db, monkeypatch):
    """An artist with only a wikidata relation still gets a bio via enwiki."""
    _create_metadata_table(test_db)
    current_url = ""

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            if "en.wikipedia.org/api/rest_v1" in current_url:
                return WIKI_SUMMARY
            if "wikidata.org" in current_url:
                return WIKIDATA_ENTITY
            if "inc=url-rels" in current_url:
                return {
                    "relations": [
                        {
                            "type": "wikidata",
                            "url": {
                                "resource": "https://www.wikidata.org/wiki/Q1064925"
                            },
                        }
                    ]
                }
            return MB_SEARCH_RESULT

    def fake_get(url, *args, **kwargs):
        nonlocal current_url
        current_url = url
        return FakeResponse()

    monkeypatch.setattr(requests, "get", fake_get)

    fetch_and_cache_artist_metadata("Radiohead")

    assert _read_bio(test_db, "Radiohead").startswith("Radiohead are")


def test_bio_handles_encoded_title(test_db, monkeypatch):
    """A percent-encoded wikipedia title must not get encoded twice."""
    _create_metadata_table(test_db)
    urls: list[str] = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            if "en.wikipedia.org/api/rest_v1" in urls[-1]:
                return WIKI_SUMMARY
            if "inc=url-rels" in urls[-1]:
                return {
                    "relations": [
                        {
                            "type": "wikipedia",
                            "url": {
                                "resource": "https://en.wikipedia.org/wiki/Nine%20Inch%20Nails"
                            },
                        }
                    ]
                }
            return MB_SEARCH_RESULT

    def fake_get(url, *args, **kwargs):
        urls.append(url)
        return FakeResponse()

    monkeypatch.setattr(requests, "get", fake_get)

    fetch_and_cache_artist_metadata("Nine Inch Nails")

    summary_urls = [u for u in urls if "rest_v1" in u]
    assert summary_urls[0].endswith("/summary/Nine%20Inch%20Nails")


def test_bio_handles_non_ascii_title(test_db, monkeypatch):
    """A non-ASCII wikipedia title encodes to UTF-8 percent escapes once."""
    _create_metadata_table(test_db)
    urls: list[str] = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            if "en.wikipedia.org/api/rest_v1" in urls[-1]:
                return WIKI_SUMMARY
            if "inc=url-rels" in urls[-1]:
                return {
                    "relations": [
                        {
                            "type": "wikipedia",
                            "url": {
                                "resource": "https://en.wikipedia.org/wiki/Beyoncé"
                            },
                        }
                    ]
                }
            return MB_SEARCH_RESULT

    def fake_get(url, *args, **kwargs):
        urls.append(url)
        return FakeResponse()

    monkeypatch.setattr(requests, "get", fake_get)

    fetch_and_cache_artist_metadata("Beyoncé")

    summary_urls = [u for u in urls if "rest_v1" in u]
    assert summary_urls[0].endswith("/summary/Beyonc%C3%A9")


def test_bio_null_on_failure(test_db, monkeypatch):
    """An artist with no MB match caches a NULL bio."""
    _create_metadata_table(test_db)

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"artists": []}

    monkeypatch.setattr(requests, "get", FakeResponse())

    fetch_and_cache_artist_metadata("No Such Artist")

    assert _read_bio(test_db, "No Such Artist") is None
