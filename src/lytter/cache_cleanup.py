#!/usr/bin/env python3
"""Delete orphan rows from the metadata cache tables.

Cache rows whose artist (or artist + track) no longer appears in the
scrobble library can never be served again. Over time they bloat the
database file. This script removes them, with a dry run by default.
"""

import argparse
import sqlite3
from pathlib import Path

from lytter.app import DB_NAME

# Table, key columns, and whether the key spans several columns.
CACHE_TABLES: list[tuple[str, tuple[str, ...]]] = [
    ("artist_genres", ("artist",)),
    ("artist_metadata", ("artist",)),
    ("track_metadata", ("artist", "track")),
]


def _orphan_filter(table: str, columns: tuple[str, ...]) -> str:
    """Build the WHERE clause against the temp library lookup tables."""
    if len(columns) == 1:
        match = f"l.artist = {table}.artist"
    else:
        match = " AND ".join(f"l.{col} = {table}.{col}" for col in columns)
    return f"NOT EXISTS (SELECT 1 FROM {TEMP_TABLES[columns]} l WHERE {match})"


# Key columns -> temp lookup table name.
TEMP_TABLES: dict[tuple[str, ...], str] = {
    ("artist",): "lib_artists",
    ("artist", "track"): "lib_tracks",
}


def _build_lookups(conn: sqlite3.Connection) -> None:
    """Materialize indexed library keys so orphan lookups stay fast."""
    for (artist_col, *rest), temp_name in TEMP_TABLES.items():
        track_col = rest[0] if rest else None
        select = (
            f"SELECT DISTINCT {artist_col}, {track_col} FROM musiclibrary"
            if track_col
            else f"SELECT DISTINCT {artist_col} FROM musiclibrary"
        )
        conn.execute(f"CREATE TEMP TABLE {temp_name} AS {select}")
        cols = f"{artist_col}, {track_col}" if track_col else artist_col
        conn.execute(f"CREATE INDEX temp.{temp_name}_idx ON {temp_name}({cols})")


def _orphan_count(
    conn: sqlite3.Connection, table: str, columns: tuple[str, ...]
) -> int:
    return conn.execute(
        f"SELECT COUNT(*) FROM {table} WHERE {_orphan_filter(table, columns)}"
    ).fetchone()[0]


def cleanup_stale_cache_entries(
    db_name: str, *, execute: bool = False, vacuum: bool = False
) -> dict[str, int]:
    """Delete orphan cache rows and return the affected count per table.

    Without ``execute`` the function only counts what it would delete.
    ``vacuum`` reclaims the file space after deleting.
    """
    if not Path(db_name).exists():
        print(f"Error: Database file not found at {db_name}")
        return {}
    counts: dict[str, int] = {}
    with sqlite3.connect(db_name) as conn:
        _build_lookups(conn)
        for table, columns in CACHE_TABLES:
            if execute:
                cursor = conn.execute(
                    f"DELETE FROM {table} WHERE {_orphan_filter(table, columns)}"
                )
                counts[table] = cursor.rowcount
            else:
                counts[table] = _orphan_count(conn, table, columns)
        if execute and vacuum:
            conn.commit()
            conn.isolation_level = None
            conn.execute("VACUUM")
            conn.isolation_level = "DEFERRED"
    return counts


def main() -> None:
    """Run the cache cleanup script."""
    parser = argparse.ArgumentParser(
        description="Remove orphan rows from the metadata cache tables."
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually delete orphan rows (default is dry run)",
    )
    parser.add_argument(
        "--vacuum",
        action="store_true",
        help="Run VACUUM after deleting to reclaim file space (implies --execute)",
    )
    args = parser.parse_args()
    execute = args.execute or args.vacuum

    mode = "EXECUTE" if execute else "DRY RUN"
    if args.vacuum:
        mode += " + VACUUM"
    print("Orphan cache row cleanup")
    print(f"  Database: {DB_NAME}")
    print(f"  Mode: {mode}")

    counts = cleanup_stale_cache_entries(
        str(DB_NAME), execute=execute, vacuum=args.vacuum
    )
    for table, count in counts.items():
        print(f"  {table}: {count} orphan rows {'deleted' if execute else 'found'}")
    if not execute:
        print("Dry run. Run again with --execute to delete, --vacuum to reclaim space.")


if __name__ == "__main__":
    main()
