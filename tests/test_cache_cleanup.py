"""Tests for the cache table cleanup script."""

import sqlite3

from lytter.cache_cleanup import cleanup_stale_cache_entries


def _seed(db_path):
    with sqlite3.connect(db_path) as conn:
        conn.execute("""
            CREATE TABLE musiclibrary (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                artist TEXT NOT NULL,
                track TEXT NOT NULL,
                timestamp INTEGER UNIQUE NOT NULL
            )
        """)
        conn.execute(
            "INSERT INTO musiclibrary (artist, track, timestamp) VALUES (?, ?, ?)",
            ("Radiohead", "Weird Fishes", 1700000000),
        )
        for table, columns in (
            ("artist_genres", "artist TEXT, tags TEXT, fetched_at INTEGER"),
            (
                "artist_metadata",
                "artist TEXT, bio TEXT, similar_artists TEXT, fetched_at INTEGER",
            ),
        ):
            conn.execute(f"CREATE TABLE {table} ({columns})")
            conn.execute(
                f"INSERT INTO {table} (artist) VALUES ('Radiohead'), ('Old Name')"
            )
        conn.execute("""
            CREATE TABLE track_metadata (
                artist TEXT, track TEXT, release_date TEXT, popularity INTEGER,
                album_art_url TEXT, global_listeners INTEGER, global_plays INTEGER,
                fetched_at INTEGER
            )
        """)
        conn.execute(
            "INSERT INTO track_metadata (artist, track) VALUES ('Radiohead', 'Weird Fishes'), ('Old Name', 'Junk')"
        )


def test_removes_orphans_and_keeps_real_rows(tmp_path):
    """Cache rows for artists outside musiclibrary go, real rows stay."""
    db = tmp_path / "test.db"
    _seed(str(db))

    counts = cleanup_stale_cache_entries(str(db), execute=True)

    assert counts == {"artist_genres": 1, "artist_metadata": 1, "track_metadata": 1}
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT artist FROM artist_genres").fetchall() == [
            ("Radiohead",)
        ]
        assert conn.execute("SELECT artist, track FROM track_metadata").fetchall() == [
            ("Radiohead", "Weird Fishes")
        ]


EXPECTED_SEED_ROWS = 2


def test_dry_run_deletes_nothing(tmp_path):
    """Without execute, the function only counts."""
    db = tmp_path / "test.db"
    _seed(str(db))

    counts = cleanup_stale_cache_entries(str(db))

    assert counts == {"artist_genres": 1, "artist_metadata": 1, "track_metadata": 1}
    with sqlite3.connect(db) as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM artist_genres").fetchone()[0]
            == EXPECTED_SEED_ROWS
        )


def test_vacuum_runs_without_error(tmp_path):
    """VACUUM only runs on request and must not change the data."""
    db = tmp_path / "test.db"
    _seed(str(db))

    cleanup_stale_cache_entries(str(db), execute=True, vacuum=True)

    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM artist_genres").fetchone()[0] == 1
